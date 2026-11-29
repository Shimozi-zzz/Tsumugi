import asyncio
from collections import Counter
import logging
import os
from pathlib import Path
import string
import sys
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from backend.api.scraper import SSE_HEADERS, _background_download_screenshots, _format_sse
from backend.api.settings import DEFAULT_SETTINGS
from backend.core.os_adapter import os_adapter
from backend.core.scraper_settings import load_scraper_settings
from backend.db.database import get_db
from backend.db.models import AppStateSetting, Game, GameMediaPath, PlayRecord
from backend.schemas import (
    BackupCreateRequest,
    BatchImportRequest,
    BatchScanRequest,
    BrowsePathRequest,
    StopRunningRequest,
    ValidatePathRequest,
)
from backend.scrapers.aggregator import MetadataAggregator
from backend.scrapers.base import normalize_platform_badge
from backend.services.asset_downloader import download_game_assets
from backend.services.backup_service import (
    create_auto_snapshot,
    create_save_backup,
    delete_save_backup,
    list_save_backups,
    restore_save_backup,
)
from backend.services.batch_scanner import scan_game_directory
from backend.services.media_service import generate_pinyin_initials
from backend.services.process_tracker import process_tracker

logger = logging.getLogger("tsumugi.api.library_tools")
router = APIRouter(prefix="/api/library", tags=["LibraryTools"])


# ──────────────────── 1. 实时运行状态轮询与停止 ────────────────────


@router.get("/running")
async def get_running_status() -> dict[str, Any]:
    """查询当前运行中游戏的实时状态与精确计时（前端轮询接口）"""
    return process_tracker.get_status()


@router.post("/running/stop")
async def stop_running_game(
    payload: StopRunningRequest | None = None,
) -> dict[str, Any]:
    """
    结束当前运行会话并落盘游玩时长：
    - Linux 模拟环境：模拟游戏退出、触发落盘并返回详情页；
    - Windows 生产环境：停止追踪（可选结束进程）并落盘。
    """
    terminate = bool(payload.terminate_process) if payload else False
    return await process_tracker.stop_tracking(terminate_process=terminate)


# ──────────────────── 2. 本地目录批量扫描与批量入库 ────────────────────


@router.post("/scan-directory")
async def scan_directory(
    payload: BatchScanRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """扫描目标根目录一级子目录，自动过滤干扰 .exe 并返回候选导入清单"""
    stmt = select(Game).options(selectinload(Game.media))
    existing_games = list((await db.execute(stmt)).scalars().all())
    existing_exes = {g.media.exe_path for g in existing_games if g.media and g.media.exe_path}
    existing_titles = {g.title for g in existing_games if g.title}

    try:
        candidates = scan_game_directory(
            payload.root_dir,
            existing_exes=existing_exes,
            existing_titles=existing_titles,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    return {
        "root_dir": payload.root_dir,
        "count": len(candidates),
        "items": [c.model_dump() for c in candidates],
    }


def _invalidate_backdrop_cache() -> None:
    from backend.api.media import invalidate_backdrop_cache

    invalidate_backdrop_cache()


async def _load_batch_scraper_config(db: AsyncSession) -> tuple[MetadataAggregator, str]:
    settings_rows = (await db.execute(select(AppStateSetting))).scalars().all()
    cfg = {**DEFAULT_SETTINGS, **{row.key: row.value for row in settings_rows}}
    proxy_url = str(cfg.get("proxy_url") or "")
    api_keys = cfg.get("api_keys") if isinstance(cfg.get("api_keys"), dict) else {}
    allow_nsfw = bool(cfg.get("allow_nsfw_scrape", True))

    aggregator = MetadataAggregator(
        proxy_url=proxy_url,
        api_keys=api_keys,
        allow_nsfw=allow_nsfw,
        scraper_settings=load_scraper_settings(db_cfg=cfg),
    )
    return aggregator, proxy_url


def _build_game_from_batch_item(
    item: Any,
    scraped_item: Any,
    matched_sources: list[str],
) -> Game:
    final_title = (
        scraped_item.title
        if scraped_item and scraped_item.title
        else item.title.strip()
    )
    game = Game(
        title=final_title,
        sub_title=scraped_item.sub_title if scraped_item else "",
        pinyin_initials=generate_pinyin_initials(final_title),
        developer=scraped_item.developer if scraped_item else "",
        publisher=scraped_item.publisher if scraped_item else "",
        release_date=scraped_item.release_date if scraped_item else "",
        synopsis=scraped_item.synopsis if scraped_item else "",
        tags=scraped_item.tags if scraped_item else [],
        status="todo",
        edition=item.edition or "collector",
        is_nsfw=scraped_item.is_nsfw if scraped_item else False,
        source_platform=normalize_platform_badge(
            scraped_item.source if (scraped_item and matched_sources) else "PC",
            scraped_item.extra_ids if scraped_item else None,
        ),
        bangumi_id=(
            str(
                scraped_item.bangumi_id
                or (scraped_item.extra_ids or {}).get("bgm")
                or (scraped_item.extra_ids or {}).get("bangumi")
                or ""
            ).strip()
            if scraped_item
            else ""
        ),
        external_ids=scraped_item.extra_ids if scraped_item else {},
        locked_fields=[],
    )
    game.media = GameMediaPath(
        exe_path=item.exe_path.strip(),
        launch_mode=item.launch_mode or "direct",
        save_dir=item.save_dir.strip(),
        screenshot_dir=item.screenshot_dir.strip(),
        pv_url_or_path=scraped_item.pv_url if scraped_item else "",
    )
    game.play_record = PlayRecord(total_seconds=0)
    return game


async def _download_single_batch_asset(
    dl_sem: asyncio.Semaphore,
    game_obj: Game,
    s_item: Any,
    proxy_url: str,
) -> tuple[Game, dict[str, str]]:
    async with dl_sem:
        try:
            downloaded = await download_game_assets(
                game_id=game_obj.id,
                cover_url=s_item.cover_url,
                logo_url=s_item.logo_url,
                hero_bg_url=s_item.hero_bg_url,
                pv_url=s_item.pv_url,
                screenshots=s_item.screenshots,
                proxy_url=proxy_url,
                download_screenshots=False,
            )
            return game_obj, downloaded
        except Exception as exc:
            logger.warning("Batch asset download failed for %r: %s", game_obj.title, exc)
            return game_obj, {}


def _apply_downloaded_assets_to_game(game_obj: Game, downloaded: dict[str, str]) -> None:
    if not game_obj.media or not downloaded:
        return
    if downloaded.get("cover_path"):
        game_obj.media.cover_path = downloaded["cover_path"]
    if downloaded.get("cover_thumb_path"):
        game_obj.media.cover_thumb_path = downloaded["cover_thumb_path"]
    if downloaded.get("logo_path"):
        game_obj.media.logo_path = downloaded["logo_path"]
    if downloaded.get("hero_bg_path"):
        game_obj.media.hero_bg_path = downloaded["hero_bg_path"]


async def _finalize_batch_commit(
    db: AsyncSession,
    imported_ids: list[int],
    asset_targets: list[tuple[Any, Game, Any]],
    proxy_url: str,
) -> None:
    if imported_ids:
        setting = await db.get(AppStateSetting, "last_active_game_id")
        if setting:
            setting.value = imported_ids[-1]
        else:
            db.add(AppStateSetting(key="last_active_game_id", value=imported_ids[-1]))

    await db.commit()
    if imported_ids:
        _invalidate_backdrop_cache()

    for item, game_obj, scraped_item in asset_targets:
        if not item.screenshot_dir.strip() and getattr(scraped_item, "screenshots", None):
            asyncio.create_task(
                _background_download_screenshots(
                    game_id=game_obj.id,
                    screenshots=list(scraped_item.screenshots),
                    proxy_url=proxy_url,
                    max_screenshots=6,
                )
            )


@router.post("/batch-import")
async def batch_import_games(
    payload: BatchImportRequest,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """批量导入扫描出的本地游戏（支持可选自动并发刮削元数据与视觉资产）"""
    if not payload.items:
        return {"imported_count": 0, "imported_ids": [], "errors": [], "games": []}

    try:
        await asyncio.to_thread(create_auto_snapshot, tag="pre_import", force=True)
    except Exception as exc:
        logger.warning("Pre-batch-import safety snapshot skipped: %s", exc)

    aggregator, proxy_url = await _load_batch_scraper_config(db)

    imported_ids: list[int] = []
    errors: list[dict[str, str]] = []

    # 1. 有界并发刮削元数据（纯网络 I/O，不跨协程触碰 SQLAlchemy AsyncSession）
    scraped_results: list[tuple[Any, list[str], str | None]] = []
    if payload.auto_scrape:
        scrape_sem = asyncio.Semaphore(4)

        async def _scrape_one(it: Any) -> tuple[Any, list[str], str | None]:
            async with scrape_sem:
                try:
                    agg = await aggregator.aggregate_detail(keyword=it.title)
                    if agg.get("matched_sources"):
                        return agg["item"], list(agg["matched_sources"]), None
                    return None, [], None
                except Exception as exc:
                    return None, [], str(exc)

        scraped_results = list(await asyncio.gather(*[_scrape_one(it) for it in payload.items]))
    else:
        scraped_results = [(None, [], None) for _ in payload.items]

    # 2. 单协程顺序创建数据库条目并 flush 获取 game.id
    created_records: list[tuple[Any, Game, Any]] = []
    for item, (scraped_item, matched_sources, scrape_err) in zip(payload.items, scraped_results):
        try:
            if scrape_err:
                logger.warning("Batch auto-scrape failed for %r: %s", item.title, scrape_err)

            game = _build_game_from_batch_item(item, scraped_item, matched_sources)
            db.add(game)
            await db.flush()
            imported_ids.append(game.id)
            created_records.append((item, game, scraped_item))
        except Exception as exc:
            errors.append({"title": item.title, "error": str(exc)})

    # 3. 有界并发下载 Cover / Logo / Hero，截图交由后台任务异步拉取
    asset_targets = [(item, game, scraped_item) for item, game, scraped_item in created_records if scraped_item]
    if asset_targets:
        dl_sem = asyncio.Semaphore(4)
        dl_outcomes = await asyncio.gather(
            *[
                _download_single_batch_asset(dl_sem, game_obj, s_item, proxy_url)
                for _it, game_obj, s_item in asset_targets
            ]
        )
        for game_obj, downloaded in dl_outcomes:
            _apply_downloaded_assets_to_game(game_obj, downloaded)

    await _finalize_batch_commit(db, imported_ids, asset_targets, proxy_url)
    return {
        "imported_count": len(imported_ids),
        "imported_ids": imported_ids,
        "errors": errors,
    }


@router.post("/batch-import/stream")
async def batch_import_games_stream(
    payload: BatchImportRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """SSE 流式批量导入：分阶段实时推送 scraping / saving / downloading 进度，避免前端盲等"""
    total = len(payload.items)

    async def _event_gen():
        yield _format_sse("meta", {"total": total, "auto_scrape": payload.auto_scrape})
        if total == 0:
            yield _format_sse("done", {"imported_count": 0, "imported_ids": [], "errors": []})
            return

        try:
            await asyncio.to_thread(create_auto_snapshot, tag="pre_import", force=True)
        except Exception as exc:
            logger.warning("Pre-batch-import safety snapshot skipped: %s", exc)

        aggregator, proxy_url = await _load_batch_scraper_config(db)

        imported_ids: list[int] = []
        errors: list[dict[str, str]] = []

        # 1. 有界并发刮削元数据（每完成 1 项推送一次 progress chunk）
        scraped_results: list[tuple[Any, list[str], str | None]] = [(None, [], None) for _ in payload.items]
        if payload.auto_scrape:
            scrape_sem = asyncio.Semaphore(4)

            async def _scrape_one(idx: int, it: Any) -> tuple[int, Any, list[str], str | None, str]:
                async with scrape_sem:
                    try:
                        agg = await aggregator.aggregate_detail(keyword=it.title)
                        if agg.get("matched_sources"):
                            return idx, agg["item"], list(agg["matched_sources"]), None, it.title
                        return idx, None, [], None, it.title
                    except Exception as exc:
                        return idx, None, [], str(exc), it.title

            scrape_tasks = [asyncio.create_task(_scrape_one(i, it)) for i, it in enumerate(payload.items)]
            done_scrape = 0
            try:
                for fut in asyncio.as_completed(scrape_tasks):
                    idx, s_item, matched, s_err, raw_title = await fut
                    scraped_results[idx] = (s_item, matched, s_err)
                    done_scrape += 1
                    if await request.is_disconnected():
                        return
                    yield _format_sse(
                        "chunk",
                        {
                            "phase": "scraping",
                            "completed": done_scrape,
                            "total": total,
                            "current_title": raw_title,
                        },
                    )
            finally:
                for t in scrape_tasks:
                    if not t.done():
                        t.cancel()

        # 2. 单协程顺序写库并 flush 获取 game.id
        created_records: list[tuple[Any, Game, Any]] = []
        for idx, (item, (scraped_item, matched_sources, scrape_err)) in enumerate(
            zip(payload.items, scraped_results), start=1
        ):
            if await request.is_disconnected():
                return
            try:
                if scrape_err:
                    logger.warning("Batch auto-scrape failed for %r: %s", item.title, scrape_err)
                game = _build_game_from_batch_item(item, scraped_item, matched_sources)
                db.add(game)
                await db.flush()
                imported_ids.append(game.id)
                created_records.append((item, game, scraped_item))
            except Exception as exc:
                errors.append({"title": item.title, "error": str(exc)})
            yield _format_sse(
                "chunk",
                {
                    "phase": "saving",
                    "completed": idx,
                    "total": total,
                    "current_title": (scraped_item.title if scraped_item and scraped_item.title else item.title),
                },
            )

        # 3. 有界并发下载 Cover / Logo / Hero
        asset_targets = [(item, game, scraped_item) for item, game, scraped_item in created_records if scraped_item]
        if asset_targets:
            dl_sem = asyncio.Semaphore(4)
            dl_total = len(asset_targets)
            dl_tasks = [
                asyncio.create_task(_download_single_batch_asset(dl_sem, g_obj, s_it, proxy_url))
                for _it, g_obj, s_it in asset_targets
            ]
            done_dl = 0
            try:
                for fut in asyncio.as_completed(dl_tasks):
                    game_obj, downloaded = await fut
                    _apply_downloaded_assets_to_game(game_obj, downloaded)
                    done_dl += 1
                    if await request.is_disconnected():
                        break
                    yield _format_sse(
                        "chunk",
                        {
                            "phase": "downloading",
                            "completed": done_dl,
                            "total": dl_total,
                            "current_title": game_obj.title,
                        },
                    )
            finally:
                for t in dl_tasks:
                    if not t.done():
                        t.cancel()

        await _finalize_batch_commit(db, imported_ids, asset_targets, proxy_url)
        yield _format_sse(
            "done",
            {
                "imported_count": len(imported_ids),
                "imported_ids": imported_ids,
                "errors": errors,
            },
        )

    return StreamingResponse(_event_gen(), media_type="text/event-stream", headers=SSE_HEADERS)


# ──────────────────── 3. 存档目录一键快照备份与恢复 ────────────────────


@router.get("/backups/{game_id}")
async def get_game_backups(game_id: int) -> dict[str, Any]:
    return {"game_id": game_id, "items": list_save_backups(game_id)}


@router.post("/backups/{game_id}")
async def create_game_backup(
    game_id: int,
    payload: BackupCreateRequest | None = None,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    stmt = select(Game).where(Game.id == game_id).options(selectinload(Game.media))
    game = (await db.execute(stmt)).scalar_one_or_none()
    if not game or not game.media:
        raise HTTPException(status_code=404, detail="未找到指定游戏")

    try:
        return create_save_backup(
            game_id=game_id,
            save_dir=game.media.save_dir,
            note=payload.note if payload else "",
        )
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/backups/{game_id}/{filename}")
async def remove_game_backup(game_id: int, filename: str) -> dict[str, Any]:
    try:
        deleted = delete_save_backup(game_id, filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not deleted:
        raise HTTPException(status_code=404, detail="未找到指定的备份文件")
    return {"deleted": True, "filename": filename}


@router.post("/backups/{game_id}/{filename}/restore")
async def restore_game_backup_endpoint(
    game_id: int,
    filename: str,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    stmt = select(Game).where(Game.id == game_id).options(selectinload(Game.media))
    game = (await db.execute(stmt)).scalar_one_or_none()
    if not game or not game.media or not game.media.save_dir:
        raise HTTPException(status_code=400, detail="未找到游戏或尚未绑定存档目录")

    try:
        return restore_save_backup(game_id, game.media.save_dir, filename)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ──────────────────── 4. 游戏库聚合统计 ────────────────────


@router.get("/stats")
async def get_library_stats(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    stmt = select(Game).options(selectinload(Game.play_record))
    games = list((await db.execute(stmt)).scalars().all())

    status_counts = Counter(g.status for g in games)
    tag_counts = Counter(t for g in games for t in (g.tags or []) if t)
    total_seconds = sum(
        g.play_record.total_seconds for g in games if g.play_record
    )

    return {
        "total_games": len(games),
        "status_counts": {
            "todo": status_counts.get("todo", 0),
            "playing": status_counts.get("playing", 0),
            "done": status_counts.get("done", 0),
        },
        "total_play_seconds": total_seconds,
        "top_tags": [{"tag": k, "count": v} for k, v in tag_counts.most_common(40)],
    }


# ──────────────────── 5. 跨平台本地路径辅助浏览与校验 ────────────────────


def _list_windows_drives() -> list[dict[str, Any]]:
    drives: list[dict[str, Any]] = []
    for letter in string.ascii_uppercase:
        root = Path(f"{letter}:\\")
        if root.exists():
            drives.append({"name": f"{letter}:\\", "path": str(root), "is_dir": True})
    return drives


@router.post("/browse-path")
async def browse_local_path(payload: BrowsePathRequest) -> dict[str, Any]:
    """跨平台轻量级本地目录浏览（纯 Web 模式下用于选择可执行文件，不依赖 GUI 弹窗）"""
    raw = (payload.path or "").strip()
    exts = {e.lower() if e.startswith(".") else f".{e.lower()}" for e in payload.extensions if e}

    if not raw:
        if sys.platform == "win32":
            return {
                "current_dir": "",
                "parent_dir": None,
                "platform": os_adapter.platform_name,
                "entries": _list_windows_drives(),
            }
        target = Path.home()
    else:
        target = Path(raw).expanduser()
        if target.is_file():
            target = target.parent

    if not target.exists() or not target.is_dir():
        target = Path.home() if Path.home().exists() else Path(os.getcwd())

    resolved = target.resolve()
    parent_dir: str | None
    if sys.platform == "win32" and resolved.parent == resolved:
        parent_dir = ""
    elif resolved.parent != resolved:
        parent_dir = str(resolved.parent)
    else:
        parent_dir = None

    dirs: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    try:
        for child in resolved.iterdir():
            name = child.name
            if name.startswith(".") and raw == "":
                continue
            try:
                is_dir = child.is_dir()
            except OSError:
                continue
            if is_dir:
                dirs.append({"name": name, "path": str(child), "is_dir": True})
            else:
                if exts and child.suffix.lower() not in exts:
                    continue
                files.append({"name": name, "path": str(child), "is_dir": False})
    except PermissionError:
        pass

    dirs.sort(key=lambda item: item["name"].lower())
    files.sort(key=lambda item: item["name"].lower())

    return {
        "current_dir": str(resolved),
        "parent_dir": parent_dir,
        "platform": os_adapter.platform_name,
        "entries": (dirs + files)[:200],
    }


@router.post("/validate-path")
async def validate_local_path(payload: ValidatePathRequest) -> dict[str, Any]:
    """校验用户输入的启动程序路径或 URI 协议"""
    raw = (payload.path or "").strip()
    if not raw:
        return {
            "valid": False,
            "exists": False,
            "is_uri": False,
            "is_file": False,
            "normalized_path": "",
            "platform": os_adapter.platform_name,
        }

    lower = raw.lower()
    is_uri = any(
        lower.startswith(prefix)
        for prefix in ("steam://", "http://", "https://", "com.epicgames.launcher://")
    )
    if is_uri:
        return {
            "valid": True,
            "exists": True,
            "is_uri": True,
            "is_file": False,
            "normalized_path": raw,
            "platform": os_adapter.platform_name,
        }

    p = Path(raw).expanduser()
    exists = p.exists()
    is_file = p.is_file()
    return {
        "valid": bool(is_file or sys.platform != "win32"),
        "exists": exists,
        "is_uri": False,
        "is_file": is_file,
        "normalized_path": str(p),
        "platform": os_adapter.platform_name,
    }
