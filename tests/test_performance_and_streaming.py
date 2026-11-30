from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload

from backend.api import library_tools as library_tools_api
from backend.api import media as media_api
from backend.api import scraper as scraper_api
from backend.core import scraper_settings as scraper_settings_mod
from backend.core.http_client import (
    DEFAULT_POOL_LIMITS,
    _ENABLE_HTTP2,
    build_pooled_async_client,
    close_shared_transports,
    get_cached_proxy_url,
    get_shared_transport,
    invalidate_proxy_url_cache,
    normalize_proxy_url,
)
from backend.core.scraper_cache import AsyncTTLCache, ByteLRUTTLCache, clear_scraper_caches
from backend.services.asset_downloader import _build_asset_headers
from backend.db.database import Base, get_db
from backend.db.models import AppStateSetting, Game, GameMediaPath, PlayRecord
from backend.main import app
from backend.scrapers import asset_search as asset_search_mod
from backend.scrapers.asset_search import AssetCandidate
from backend.scrapers.bangumi import BangumiScraper
from backend.scrapers.base import BaseScraper, ScraperGameDetail, ScraperRequestError, ScraperSearchResult
from backend.scrapers.dlsite import DLsiteScraper
from backend.scrapers.kungal import KungalScraper, _WORKING_DETAIL_IDX, _WORKING_SEARCH_IDX
from backend.scrapers.manager import ScraperManager
from backend.scrapers.steam import SteamScraper
from backend.scrapers.vndb import VNDBScraper
from backend.scrapers.ymgal import YMGalScraper, _TOKEN_CACHE as _YMGAL_TOKEN_CACHE


def _parse_sse_events(body_text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    normalized = body_text.replace("\r\n", "\n")
    for block in normalized.split("\n\n"):
        if not block.strip():
            continue
        ev_name = "message"
        data_lines: list[str] = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if data_lines:
            events.append((ev_name, json.loads("\n".join(data_lines))))
    return events


class _TimedFakeScraper(BaseScraper):
    def __init__(
        self,
        source_id: str,
        *,
        results: list[ScraperSearchResult] | None = None,
        details: dict[str, ScraperGameDetail] | None = None,
        delay: float = 0.0,
        error: Exception | None = None,
        direct_prefix: str = "",
    ) -> None:
        super().__init__()
        self.source_id = source_id
        self.source_name = source_id.upper()
        self.display_name = source_id.upper()
        self._results = results or []
        self._details = details or {}
        self._delay = delay
        self._error = error
        self._direct_prefix = direct_prefix

    def parse_direct_id(self, query: str) -> str | None:
        if self._direct_prefix and query.startswith(self._direct_prefix):
            return query[len(self._direct_prefix) :]
        return None

    async def search(self, query: str, limit: int = 8) -> list[ScraperSearchResult]:
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        if self._error:
            raise self._error
        return list(self._results[:limit])

    async def get_detail(self, source_id: str) -> ScraperGameDetail | None:
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        if self._error:
            raise self._error
        return self._details.get(source_id)


class HttpPoolAndCacheTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_shared_transport_reuse_isolation_and_close(self) -> None:
        t1 = get_shared_transport("")
        t2 = get_shared_transport("")
        t_proxy = get_shared_transport("http://127.0.0.1:7890")
        self.assertIsNotNone(t1)
        self.assertIs(t1, t2)
        self.assertIsNot(t1, t_proxy)

        async with build_pooled_async_client(proxy_url="") as c1:
            self.assertIs(c1._transport, t1)
        # 常规 async with 退出后共享池依然存活
        self.assertIs(get_shared_transport(""), t1)

        await close_shared_transports()
        t3 = get_shared_transport("")
        self.assertIsNot(t1, t3)
        await close_shared_transports()

    async def test_ttl_cache_singleflight_expiry_and_clone(self) -> None:
        cache = AsyncTTLCache(max_size=4, ttl=60.0)
        calls = 0

        async def _fetch() -> list[ScraperSearchResult]:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.03)
            return [ScraperSearchResult(source="vndb", source_id="v1", title="Test Game")]

        # 并发相同 key 应只触发一次底层请求（singleflight）
        r1, r2 = await asyncio.gather(
            cache.get_or_fetch(
                "k1",
                _fetch,
                clone_fn=lambda xs: [x.model_copy(deep=True) for x in xs],
                should_cache=bool,
            ),
            cache.get_or_fetch(
                "k1",
                _fetch,
                clone_fn=lambda xs: [x.model_copy(deep=True) for x in xs],
                should_cache=bool,
            ),
        )
        self.assertEqual(calls, 1)
        # 外部修改返回对象不得污染缓存内部对象
        r1[0].already_in_library = True
        r3 = await cache.get_or_fetch(
            "k1",
            _fetch,
            clone_fn=lambda xs: [x.model_copy(deep=True) for x in xs],
            should_cache=bool,
        )
        self.assertEqual(calls, 1)
        self.assertFalse(r3[0].already_in_library)
        self.assertFalse(r2[0].already_in_library)

        # 空结果不写入缓存
        empty_calls = 0

        async def _fetch_empty() -> list[ScraperSearchResult]:
            nonlocal empty_calls
            empty_calls += 1
            return []

        await cache.get_or_fetch("empty", _fetch_empty, should_cache=bool)
        await cache.get_or_fetch("empty", _fetch_empty, should_cache=bool)
        self.assertEqual(empty_calls, 2)

    async def test_byte_lru_ttl_cache_budget_eviction_and_expiry(self) -> None:
        cache = ByteLRUTTLCache(max_bytes=10, max_entry_bytes=6, ttl=1.0, max_entries=8)
        self.assertFalse(cache.set("empty", b"", "image/png"))
        self.assertFalse(cache.set("too_big", b"1234567", "image/png"))
        self.assertTrue(cache.set("a", b"aaaaa", "image/png"))
        self.assertTrue(cache.set("b", b"bbbbb", "image/jpeg"))
        self.assertEqual(cache.total_bytes, 10)

        # 访问 a 使其成为 MRU，随后写入 c 应淘汰 LRU 的 b
        self.assertEqual(cache.get("a"), (b"aaaaa", "image/png"))
        self.assertTrue(cache.set("c", b"cccc", "image/webp"))
        self.assertIsNone(cache.get("b"))
        self.assertEqual(cache.get("a"), (b"aaaaa", "image/png"))
        self.assertEqual(cache.get("c"), (b"cccc", "image/webp"))
        self.assertEqual(cache.total_bytes, 9)

        # 验证 TTL 过期扣减字节配额
        short_cache = ByteLRUTTLCache(max_bytes=64, max_entry_bytes=32, ttl=1.0)
        now = [100.0]
        with patch("backend.core.scraper_cache.time.monotonic", side_effect=lambda: now[0]):
            self.assertTrue(short_cache.set("k", b"1234", "image/png"))
            self.assertEqual(short_cache.total_bytes, 4)
            now[0] = 102.0
            self.assertIsNone(short_cache.get("k"))
            self.assertEqual(short_cache.total_bytes, 0)


class ScraperConcurrencyOptimizationTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_dlsite_concurrent_suggest_and_detail(self) -> None:
        scraper = DLsiteScraper(allow_nsfw=True)

        async def _mock_get(_client, url: str, *, params=None, **_kwargs):
            await asyncio.sleep(0.05)
            req = httpx.Request("GET", url, params=params)
            if "suggest" in str(url):
                site = (params or {}).get("site")
                if site == "adult-jp":
                    return httpx.Response(
                        200,
                        request=req,
                        json={"work": [{"workno": "RJ01012345", "work_name": "R18 Work", "maker_name": "CircleA"}]},
                    )
                return httpx.Response(
                    200,
                    request=req,
                    json={"work": [{"workno": "RJ01099999", "work_name": "AllAge Work", "maker_name": "CircleB"}]},
                )
            if "product.json" in str(url):
                if "/pro/" in str(url) and (params or {}).get("locale") == "ja_JP":
                    return httpx.Response(
                        200,
                        request=req,
                        json=[{"workno": "RJ01012345", "work_name": "Detail Hit", "maker_name": "Maker"}],
                    )
                return httpx.Response(404, request=req)
            return httpx.Response(404, request=req)

        t0 = time.monotonic()
        with patch.object(httpx.AsyncClient, "get", new=_mock_get):
            items = await scraper.search("Work", limit=8)
            detail = await scraper.get_detail("RJ01012345")
        elapsed = time.monotonic() - t0

        self.assertEqual([it.source_id for it in items], ["RJ01012345", "RJ01099999"])
        self.assertIsNotNone(detail)
        assert detail is not None
        self.assertEqual(detail.title, "Detail Hit")
        # 并发探测后总耗时远小于串行 8 次 0.05s = 0.40s
        self.assertLess(elapsed, 0.25)

    async def test_kungal_remembers_working_endpoint_index(self) -> None:
        _WORKING_SEARCH_IDX.clear()
        _WORKING_DETAIL_IDX.clear()
        scraper = KungalScraper(base_url="https://kungal.test.local")
        calls: list[str] = []

        async def _mock_get(_client, url: str, *, params=None, **_kwargs):
            calls.append(str(url))
            req = httpx.Request("GET", url, params=params)
            if str(url).endswith("/api/galgame/search"):
                return httpx.Response(
                    200,
                    request=req,
                    headers={"content-type": "application/json"},
                    json={"data": [{"gid": 42, "name": {"zh-cn": "测试作品"}}]},
                )
            return httpx.Response(404, request=req)

        with patch.object(httpx.AsyncClient, "get", new=_mock_get):
            res1 = await scraper.search("测试", limit=5)
            calls_after_first = len(calls)
            res2 = await scraper.search("测试2", limit=5)

        self.assertEqual(len(res1), 1)
        self.assertEqual(len(res2), 1)
        # 第一次试探命中索引 1（2 次请求），第二次直接命中记忆路径（仅 1 次请求）
        self.assertEqual(calls_after_first, 2)
        self.assertEqual(len(calls) - calls_after_first, 1)

    async def test_steam_detail_runs_cdn_head_probes_concurrently(self) -> None:
        scraper = SteamScraper()

        async def _mock_get(_client, url: str, *, params=None, **_kwargs):
            return httpx.Response(
                200,
                request=httpx.Request("GET", url, params=params),
                json={
                    "897220": {
                        "success": True,
                        "data": {
                            "name": "Summer Pockets",
                            "short_description": "Test",
                            "header_image": "https://cdn/header.jpg",
                        },
                    }
                },
            )

        async def _mock_head(_client, url: str, **_kwargs):
            await asyncio.sleep(0.06)
            return httpx.Response(200, request=httpx.Request("HEAD", url))

        t0 = time.monotonic()
        with (
            patch.object(httpx.AsyncClient, "get", new=_mock_get),
            patch.object(httpx.AsyncClient, "head", new=_mock_head),
        ):
            detail = await scraper.get_detail("897220")
        elapsed = time.monotonic() - t0

        self.assertIsNotNone(detail)
        # 4 个 HEAD 探测并发，总耗时应显著低于串行 4 * 0.06s = 0.24s
        self.assertLess(elapsed, 0.16)


class StreamingAndAsyncImportApiTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="tsumugi_perf_test_")
        self.tmp_dir = Path(self._tmp.name)
        self.settings_json = self.tmp_dir / "settings.json"
        self.db_path = self.tmp_dir / "test.db"
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{self.db_path.as_posix()}", future=True)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.session_maker = async_sessionmaker(
            bind=self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
        self._patch_settings = patch.object(scraper_settings_mod, "SETTINGS_JSON_PATH", self.settings_json)
        self._patch_settings.start()
        invalidate_proxy_url_cache()
        clear_scraper_caches()

        async def _override_get_db():
            async with self.session_maker() as session:
                yield session

        app.dependency_overrides[get_db] = _override_get_db

    async def asyncTearDown(self) -> None:
        app.dependency_overrides.pop(get_db, None)
        invalidate_proxy_url_cache()
        clear_scraper_caches()
        self._patch_settings.stop()
        await self.engine.dispose()
        self._tmp.cleanup()

    async def test_assets_proxy_uses_lightweight_cached_proxy_lookup(self) -> None:
        async with self.session_maker() as db:
            db.add(AppStateSetting(key="proxy_url", value=""))
            await db.commit()

        def _handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "image/png"},
                content=b"\x89PNG\r\n\x1a\n",
            )

        mock_transport = httpx.MockTransport(_handler)
        transport = httpx.ASGITransport(app=app)
        with (
            patch.object(scraper_api, "_load_aggregator", side_effect=AssertionError("Should not call _load_aggregator")),
            patch.object(
                scraper_api,
                "build_pooled_async_client",
                side_effect=lambda **_kwargs: httpx.AsyncClient(transport=mock_transport, follow_redirects=True),
            ),
        ):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                r = await client.get(
                    "/api/scraper/assets/proxy",
                    params={"url": "https://example.com/cover.png"},
                )
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.headers["content-type"], "image/png")
                self.assertEqual(r.headers.get("x-proxy-cache"), "MISS")

        async with self.session_maker() as db:
            p1 = await get_cached_proxy_url(db)
            self.assertEqual(p1, "")

    async def test_sse_search_stream_progressive_order_library_annotation_and_errors(self) -> None:
        async with self.session_maker() as db:
            g = Game(title="Summer Pockets", sub_title="サマーポケッツ", external_ids={"vndb": "v20424"})
            g.media = GameMediaPath()
            g.play_record = PlayRecord(total_seconds=0)
            db.add(g)
            await db.commit()
            existing_id = g.id

        fast_vndb = _TimedFakeScraper(
            "vndb",
            delay=0.01,
            results=[
                ScraperSearchResult(
                    source="vndb",
                    source_id="v20424",
                    title="Summer Pockets",
                    original_title="サマーポケッツ",
                    external_ids={"vndb": "v20424"},
                )
            ],
        )
        slow_ymgal = _TimedFakeScraper(
            "ymgal",
            delay=0.12,
            results=[
                ScraperSearchResult(
                    source="ymgal",
                    source_id="GA2255",
                    title="夏日口袋",
                    original_title="Summer Pockets",
                    external_ids={"ymgal": "GA2255"},
                )
            ],
        )
        broken_kungal = _TimedFakeScraper("kungal", delay=0.02, error=RuntimeError("502 Bad Gateway"))

        fake_mgr = ScraperManager(
            per_source_timeout=2.0,
            scrapers_override={
                "vndb": fast_vndb,
                "ymgal": slow_ymgal,
                "kungal": broken_kungal,
            },
        )

        transport = httpx.ASGITransport(app=app)
        with patch.object(
            scraper_api,
            "_load_scraper_context",
            return_value=(fake_mgr, None, {}, {}),
        ):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.get(
                    "/api/scraper/search/stream",
                    params={"q": "Summer Pockets"},
                )
                self.assertEqual(resp.status_code, 200)
                self.assertIn("text/event-stream", resp.headers["content-type"])

        events = _parse_sse_events(resp.text)
        self.assertEqual(events[0][0], "meta")
        self.assertEqual(events[-1][0], "done")

        chunks = [data for ev, data in events if ev == "chunk"]
        self.assertEqual(len(chunks), 3)
        # 快源 vndb 必须先于慢源 ymgal 返回
        chunk_sources = [c["source"] for c in chunks]
        self.assertLess(chunk_sources.index("vndb"), chunk_sources.index("ymgal"))

        vndb_chunk = next(c for c in chunks if c["source"] == "vndb")
        self.assertTrue(vndb_chunk["items"][0]["already_in_library"])
        self.assertEqual(vndb_chunk["items"][0]["existing_game_id"], existing_id)

        done_data = events[-1][1]
        self.assertIn("kungal", done_data["source_errors"])
        self.assertEqual(done_data["completed_count"], 3)

    async def test_sse_enrich_stream_and_assets_search_stream(self) -> None:
        ymgal_detail = ScraperGameDetail(
            source="ymgal",
            source_id="GA2255",
            title="夏日口袋",
            original_title="サマーポケッツ",
            description="中文简介内容",
            cover_url="https://cdn.ymgal.games/cover.jpg",
            external_ids={"ymgal": "GA2255", "vndb": "v20424"},
        )
        fake_mgr = ScraperManager(
            per_source_timeout=2.0,
            scrapers_override={
                "ymgal": _TimedFakeScraper("ymgal", delay=0.02, results=[ymgal_detail], details={"GA2255": ymgal_detail}),
                "vndb": _TimedFakeScraper("vndb", delay=0.05),
            },
        )

        transport = httpx.ASGITransport(app=app)
        with patch.object(
            scraper_api,
            "_load_scraper_context",
            return_value=(fake_mgr, None, {}, {}),
        ):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                r_enrich = await client.post(
                    "/api/scraper/enrich/stream",
                    json={
                        "title": "Summer Pockets",
                        "original_title": "サマーポケッツ",
                        "release_date": "2018-06-29",
                        "source": "vndb",
                        "source_id": "v20424",
                        "external_ids": {"vndb": "v20424"},
                        "mode": "all",
                    },
                )
                self.assertEqual(r_enrich.status_code, 200)

        enrich_events = _parse_sse_events(r_enrich.text)
        self.assertEqual(enrich_events[0][0], "meta")
        self.assertEqual(enrich_events[-1][0], "done")
        ym_chunk = next(d for ev, d in enrich_events if ev == "chunk" and d["source"] == "ymgal")
        self.assertEqual(len(ym_chunk["descriptions"]), 1)
        self.assertEqual(ym_chunk["covers"][0]["url"], "https://cdn.ymgal.games/cover.jpg")
        self.assertEqual(enrich_events[-1][1]["merged_external_ids"]["ymgal"], "GA2255")

        # 测试 /api/scraper/assets/search/stream（含 Hero 与 Cover 跨源去重双角色合并）
        async def _fake_sgdb(asset_type, _q, _s, steam_appid=""):
            if asset_type == "hero":
                return [
                    AssetCandidate(
                        id="sgdb-hero-1",
                        url="https://cdn.example.com/shared.jpg",
                        thumb_url="https://cdn.example.com/shared.jpg",
                        source="SteamGridDB",
                        title="SP",
                        width=1920,
                        height=620,
                    )
                ], []
            return [
                AssetCandidate(
                    id="sgdb-cov-1",
                    url="https://cdn.example.com/shared.jpg",
                    thumb_url="https://cdn.example.com/shared.jpg",
                    source="SteamGridDB",
                    title="SP",
                    width=600,
                    height=900,
                )
            ], []

        async def _empty_list(*_args, **_kwargs):
            return []

        with (
            patch.object(
                scraper_api,
                "_load_scraper_context",
                return_value=(fake_mgr, None, {"proxy_url": "", "api_keys": {"steamgriddb": "k"}}, {}),
            ),
            patch.object(asset_search_mod, "_fetch_sgdb_candidates", side_effect=_fake_sgdb),
            patch.object(asset_search_mod, "_fetch_vndb_candidates", side_effect=_empty_list),
            patch.object(asset_search_mod, "_fetch_steam_candidates", side_effect=_empty_list),
            patch.object(asset_search_mod, "_fetch_bangumi_candidates", side_effect=_empty_list),
            patch.object(asset_search_mod, "_fetch_touchgal_candidates", side_effect=_empty_list),
            patch.object(asset_search_mod, "_fetch_generic_scraper_image_candidates", side_effect=_empty_list),
        ):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                r_assets = await client.get(
                    "/api/scraper/assets/search/stream",
                    params={"asset_type": "hero", "q": "Summer Pockets", "source": "steamgriddb"},
                )
                self.assertEqual(r_assets.status_code, 200)

        asset_events = _parse_sse_events(r_assets.text)
        self.assertEqual(asset_events[0][0], "meta")
        self.assertEqual(asset_events[-1][0], "done")
        self.assertEqual(asset_events[-1][1]["count"], 1)

    async def test_import_game_downloads_screenshots_in_background_without_blocking(self) -> None:
        async def _fake_download_assets(**_kwargs):
            return {"cover_path": "assets/1/cover.webp", "cover_thumb_path": "assets/1/cover_thumb.webp"}

        async def _fake_download_screenshots(game_id: int, **_kwargs):
            await asyncio.sleep(0.18)
            return f"assets/{game_id}/screenshots"

        transport = httpx.ASGITransport(app=app)
        with (
            patch.object(scraper_api, "AsyncSessionLocal", self.session_maker),
            patch.object(scraper_api, "download_game_assets", side_effect=_fake_download_assets),
            patch.object(scraper_api, "download_game_screenshots", side_effect=_fake_download_screenshots),
        ):
            t0 = time.monotonic()
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(
                    "/api/scraper/import",
                    json={
                        "title": "Async Screenshot Game",
                        "cover_url": "https://example.com/cover.jpg",
                        "screenshots": ["https://example.com/ss1.jpg", "https://example.com/ss2.jpg"],
                        "download_screenshots": True,
                    },
                )
            elapsed = time.monotonic() - t0
            self.assertEqual(resp.status_code, 200)
            game_id = resp.json()["id"]
            # 接口应立即返回，不等待后台 0.18s 的截图下载
            self.assertLess(elapsed, 0.14)

            # 等待后台任务落盘写库
            await asyncio.sleep(0.28)
            async with self.session_maker() as db:
                saved = (
                    await db.execute(
                        select(Game).where(Game.id == game_id).options(selectinload(Game.media))
                    )
                ).scalar_one()
                assert saved.media is not None
                self.assertEqual(saved.media.screenshot_dir, f"assets/{game_id}/screenshots")

    async def test_batch_import_runs_scrape_and_asset_downloads_concurrently(self) -> None:
        async def _fake_aggregate(self_agg, keyword: str, **_kwargs):
            await asyncio.sleep(0.12)
            from backend.scrapers.base import ScrapedGameItem

            return {
                "item": ScrapedGameItem(
                    source="YMGAL",
                    external_id=f"GA-{keyword}",
                    title=keyword,
                    cover_url="https://example.com/cover.jpg",
                ),
                "matched_sources": ["ymgal"],
                "sources_detail": {},
            }

        async def _fake_dl_assets(game_id: int, **_kwargs):
            await asyncio.sleep(0.10)
            return {"cover_path": f"assets/{game_id}/cover.webp"}

        items_payload = [
            {"title": f"Game {i}", "folder_path": f"/tmp/g{i}", "exe_path": f"/tmp/g{i}/game.exe"}
            for i in range(4)
        ]

        transport = httpx.ASGITransport(app=app)
        with (
            patch.object(library_tools_api, "create_auto_snapshot", return_value=None),
            patch.object(library_tools_api.MetadataAggregator, "aggregate_detail", new=_fake_aggregate),
            patch.object(library_tools_api, "download_game_assets", side_effect=_fake_dl_assets),
        ):
            t0 = time.monotonic()
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(
                    "/api/library/batch-import",
                    json={"items": items_payload, "auto_scrape": True},
                )
            elapsed = time.monotonic() - t0

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["imported_count"], 4)
        # 4 款 * (0.12s + 0.10s) 串行需 0.88s，并发 Semaphore(4) 应显著更快
        self.assertLess(elapsed, 0.55)

    async def test_assets_proxy_ssrf_cap_and_lru_cache(self) -> None:
        upstream_calls = 0

        def _handler(request: httpx.Request) -> httpx.Response:
            nonlocal upstream_calls
            upstream_calls += 1
            url_str = str(request.url)
            if "redir-local" in url_str:
                return httpx.Response(
                    302,
                    headers={"location": "http://127.0.0.1/secret.png"},
                )
            if request.url.host == "127.0.0.1":
                return httpx.Response(
                    200,
                    headers={"content-type": "image/png"},
                    content=b"\x89PNG",
                )
            if "big-cl" in url_str:
                return httpx.Response(
                    200,
                    headers={
                        "content-type": "image/png",
                        "content-length": str(scraper_api.MAX_PROXY_IMAGE_BYTES + 100),
                    },
                    content=b"\x89PNG",
                )
            if "big-stream" in url_str:
                return httpx.Response(
                    200,
                    headers={"content-type": "image/png"},
                    content=b"X" * 128,
                )
            return httpx.Response(
                200,
                headers={"content-type": "image/png"},
                content=b"\x89PNG\r\n\x1a\n",
            )

        mock_transport = httpx.MockTransport(_handler)
        transport = httpx.ASGITransport(app=app)
        with patch.object(
            scraper_api,
            "build_pooled_async_client",
            side_effect=lambda **_kwargs: httpx.AsyncClient(transport=mock_transport, follow_redirects=True),
        ):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. 私网 SSRF 直接拒绝（不发出上游请求）
                r_ssrf1 = await client.get("/api/scraper/assets/proxy", params={"url": "http://169.254.169.254/latest"})
                r_ssrf2 = await client.get("/api/scraper/assets/proxy", params={"url": "http://10.0.0.1/cover.png"})
                self.assertEqual(r_ssrf1.status_code, 400)
                self.assertEqual(r_ssrf2.status_code, 400)
                self.assertEqual(upstream_calls, 0)

                # 2. 重定向至回环地址拒绝
                r_redir = await client.get("/api/scraper/assets/proxy", params={"url": "https://example.com/redir-local.png"})
                self.assertEqual(r_redir.status_code, 400)

                # 3. Content-Length 超过上限拒绝 (413)
                r_cl = await client.get("/api/scraper/assets/proxy", params={"url": "https://example.com/big-cl.png"})
                self.assertEqual(r_cl.status_code, 413)

                # 4. 流式响应体实际字节数超上限拒绝 (413)
                with patch.object(scraper_api, "MAX_PROXY_IMAGE_BYTES", 64):
                    r_stream_big = await client.get(
                        "/api/scraper/assets/proxy",
                        params={"url": "https://example.com/big-stream.png"},
                    )
                    self.assertEqual(r_stream_big.status_code, 413)

                # 5. LRU 缓存命中：连续请求同一图片只触发 1 次上游请求
                calls_before = upstream_calls
                r1 = await client.get("/api/scraper/assets/proxy", params={"url": "https://example.com/cached.png"})
                r2 = await client.get("/api/scraper/assets/proxy", params={"url": "https://example.com/cached.png"})
                self.assertEqual(r1.status_code, 200)
                self.assertEqual(r1.headers.get("x-proxy-cache"), "MISS")
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(r2.headers.get("x-proxy-cache"), "HIT")
                self.assertEqual(r2.content, b"\x89PNG\r\n\x1a\n")
                self.assertEqual(upstream_calls - calls_before, 1)

    async def test_refresh_game_downloads_screenshots_in_background(self) -> None:
        from backend.scrapers.base import ScrapedGameItem

        async with self.session_maker() as db:
            g = Game(title="Refresh Async SS", external_ids={"vndb": "v999"})
            g.media = GameMediaPath()
            g.play_record = PlayRecord(total_seconds=0)
            db.add(g)
            await db.commit()
            gid = g.id

        async def _fake_agg(_self, **_kwargs):
            return {
                "item": ScrapedGameItem(
                    source="VNDB",
                    external_id="v999",
                    title="Refresh Async SS",
                    cover_url="https://example.com/c.jpg",
                    screenshots=["https://example.com/s1.jpg"],
                ),
                "matched_sources": ["vndb"],
                "sources_detail": {},
            }

        dl_flags: list[bool] = []

        async def _fake_dl_assets(**kwargs):
            dl_flags.append(bool(kwargs.get("download_screenshots")))
            return {"cover_path": f"assets/{gid}/cover.webp"}

        async def _fake_dl_ss(game_id: int, **_kwargs):
            await asyncio.sleep(0.18)
            return f"assets/{game_id}/screenshots"

        transport = httpx.ASGITransport(app=app)
        with (
            patch.object(scraper_api, "AsyncSessionLocal", self.session_maker),
            patch.object(scraper_api.MetadataAggregator, "aggregate_detail", new=_fake_agg),
            patch.object(scraper_api, "download_game_assets", side_effect=_fake_dl_assets),
            patch.object(scraper_api, "download_game_screenshots", side_effect=_fake_dl_ss),
        ):
            t0 = time.monotonic()
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(f"/api/scraper/refresh/{gid}")
            elapsed = time.monotonic() - t0
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(dl_flags, [False])
            self.assertLess(elapsed, 0.14)

            await asyncio.sleep(0.28)
            async with self.session_maker() as db:
                saved = (
                    await db.execute(select(Game).where(Game.id == gid).options(selectinload(Game.media)))
                ).scalar_one()
                assert saved.media is not None
                self.assertEqual(saved.media.screenshot_dir, f"assets/{gid}/screenshots")

    async def test_batch_import_stream_emits_phase_progress_and_done(self) -> None:
        from backend.scrapers.base import ScrapedGameItem

        async def _fake_aggregate(_self, keyword: str, **_kwargs):
            await asyncio.sleep(0.02)
            return {
                "item": ScrapedGameItem(
                    source="YMGAL",
                    external_id=f"GA-{keyword}",
                    title=keyword,
                    cover_url="https://example.com/cover.jpg",
                ),
                "matched_sources": ["ymgal"],
                "sources_detail": {},
            }

        async def _fake_dl_assets(game_id: int, **_kwargs):
            await asyncio.sleep(0.02)
            return {"cover_path": f"assets/{game_id}/cover.webp"}

        items_payload = [
            {"title": f"StreamGame {i}", "folder_path": f"/tmp/sg{i}", "exe_path": f"/tmp/sg{i}/game.exe"}
            for i in range(3)
        ]

        transport = httpx.ASGITransport(app=app)
        with (
            patch.object(library_tools_api, "create_auto_snapshot", return_value=None),
            patch.object(library_tools_api.MetadataAggregator, "aggregate_detail", new=_fake_aggregate),
            patch.object(library_tools_api, "download_game_assets", side_effect=_fake_dl_assets),
        ):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(
                    "/api/library/batch-import/stream",
                    json={"items": items_payload, "auto_scrape": True},
                )

        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/event-stream", resp.headers["content-type"])
        events = _parse_sse_events(resp.text)
        self.assertEqual(events[0][0], "meta")
        self.assertEqual(events[0][1]["total"], 3)
        chunks = [d for ev, d in events if ev == "chunk"]
        phases = [c["phase"] for c in chunks]
        self.assertEqual(phases.count("scraping"), 3)
        self.assertEqual(phases.count("saving"), 3)
        self.assertEqual(phases.count("downloading"), 3)
        self.assertEqual(events[-1][0], "done")
        self.assertEqual(events[-1][1]["imported_count"], 3)
        self.assertEqual(len(events[-1][1]["imported_ids"]), 3)

    async def test_random_backdrop_threaded_cache_and_invalidation(self) -> None:
        media_api.invalidate_backdrop_cache()
        wp_dir = self.tmp_dir / "wallpapers"
        wp_dir.mkdir(parents=True, exist_ok=True)
        (wp_dir / "w1.png").write_bytes(b"\x89PNG\r\n\x1a\n")

        transport = httpx.ASGITransport(app=app)
        with (
            patch.object(media_api, "DATA_DIR", self.tmp_dir),
            patch.object(media_api, "WALLPAPERS_DIR", wp_dir),
        ):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                r1 = await client.get("/api/media/random-backdrop")
                self.assertEqual(r1.status_code, 200)
                self.assertEqual(r1.json()["pool_size"], 1)

                # 新增壁纸但在 TTL 缓存期内仍应命中旧图池
                (wp_dir / "w2.png").write_bytes(b"\x89PNG\r\n\x1a\n")
                r2 = await client.get("/api/media/random-backdrop")
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(r2.json()["pool_size"], 1)

                # 失效缓存后立即感知新增壁纸
                media_api.invalidate_backdrop_cache()
                r3 = await client.get("/api/media/random-backdrop")
                self.assertEqual(r3.status_code, 200)
                self.assertEqual(r3.json()["pool_size"], 2)

        media_api.invalidate_backdrop_cache()

    async def test_list_games_compact_mode_truncates_synopsis(self) -> None:
        long_text = "这是一段很长的剧情简介。" * 30
        async with self.session_maker() as db:
            g = Game(title="Compact Synopsis Game", synopsis=long_text)
            g.media = GameMediaPath()
            g.play_record = PlayRecord(total_seconds=0)
            db.add(g)
            await db.commit()

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_full = await client.get("/api/games")
            r_compact = await client.get("/api/games", params={"compact": "true"})

        self.assertEqual(r_full.status_code, 200)
        self.assertEqual(r_compact.status_code, 200)
        self.assertEqual(r_full.json()[0]["synopsis"], long_text)
        compact_syn = r_compact.json()[0]["synopsis"]
        self.assertLessEqual(len(compact_syn), 200)
        self.assertTrue(compact_syn.endswith("…"))

    async def test_hero_stream_cover_first_upgrades_metadata_to_hero(self) -> None:
        shared_url = "https://cdn.example.com/shared-hero-upgrade.jpg"

        async def _fake_sgdb(asset_type, _q, _s, steam_appid=""):
            if asset_type == "cover":
                return [
                    AssetCandidate(
                        id="bgm-cover-1",
                        url=shared_url,
                        thumb_url=shared_url,
                        source="bangumi",
                        title="Cover Title",
                        width=None,
                        height=None,
                    )
                ], []
            await asyncio.sleep(0.05)
            return [
                AssetCandidate(
                    id="sgdb-hero-1",
                    url=shared_url,
                    thumb_url="https://cdn.example.com/shared-hero-upgrade-thumb.jpg",
                    source="SteamGridDB",
                    title="Hero Title",
                    width=1920,
                    height=620,
                )
            ], []

        async def _empty_list(*_args, **_kwargs):
            return []

        with (
            patch.object(asset_search_mod, "_fetch_sgdb_candidates", side_effect=_fake_sgdb),
            patch.object(asset_search_mod, "_fetch_vndb_candidates", side_effect=_empty_list),
            patch.object(asset_search_mod, "_fetch_steam_candidates", side_effect=_empty_list),
            patch.object(asset_search_mod, "_fetch_bangumi_candidates", side_effect=_empty_list),
            patch.object(asset_search_mod, "_fetch_touchgal_candidates", side_effect=_empty_list),
            patch.object(asset_search_mod, "_fetch_generic_scraper_image_candidates", side_effect=_empty_list),
        ):
            events = []
            async for ev in asset_search_mod.search_asset_candidates_stream(
                asset_type="hero",
                query="Summer Pockets",
                source="steamgriddb",
                api_keys={"steamgriddb": "k"},
            ):
                events.append(ev)

        chunks = [ev["data"] for ev in events if ev["event"] == "chunk"]
        cover_chunk = next(c for c in chunks if c["role"] == "cover")
        hero_chunk = next(c for c in chunks if c["role"] == "hero")
        self.assertEqual(len(cover_chunk["new_items"]), 1)
        self.assertEqual(len(hero_chunk["updated_items"]), 1)
        upgraded = hero_chunk["updated_items"][0]
        self.assertEqual(upgraded["asset_role"], "hero")
        self.assertEqual(upgraded["asset_roles"], ["hero", "cover"])
        self.assertEqual(upgraded["source"], "SteamGridDB")
        self.assertEqual(upgraded["title"], "Hero Title")
        self.assertEqual(upgraded["width"], 1920)
        self.assertEqual(upgraded["height"], 620)

    async def test_enrich_and_enrich_stream_parity(self) -> None:
        ymgal_detail = ScraperGameDetail(
            source="ymgal",
            source_id="GA2255",
            title="夏日口袋",
            original_title="Summer Pockets",
            description="中文简介内容",
            cover_url="https://cdn.ymgal.games/cover.jpg",
            external_ids={"ymgal": "GA2255", "vndb": "v20424"},
        )
        fake_mgr = ScraperManager(
            per_source_timeout=2.0,
            scrapers_override={
                "ymgal": _TimedFakeScraper("ymgal", delay=0.01, results=[ymgal_detail], details={"GA2255": ymgal_detail}),
                "vndb": _TimedFakeScraper("vndb", delay=0.01),
            },
        )

        sync_res = await fake_mgr.enrich(
            title="Summer Pockets",
            original_title="Summer Pockets",
            source="vndb",
            source_id="v20424",
            external_ids={"vndb": "v20424"},
            mode="all",
        )

        stream_descs = []
        stream_covers = []
        done_payload = {}
        async for ev in fake_mgr.enrich_stream(
            title="Summer Pockets",
            original_title="Summer Pockets",
            source="vndb",
            source_id="v20424",
            external_ids={"vndb": "v20424"},
            mode="all",
        ):
            if ev["event"] == "chunk":
                stream_descs.extend(ev["data"]["descriptions"])
                stream_covers.extend(ev["data"]["covers"])
            elif ev["event"] == "done":
                done_payload = ev["data"]

        self.assertEqual(sync_res["descriptions"], stream_descs)
        self.assertEqual(sync_res["covers"], stream_covers)
        self.assertEqual(sync_res["merged_external_ids"], done_payload["merged_external_ids"])
        self.assertEqual(sync_res["warnings"], done_payload["warnings"])

    async def test_assets_proxy_retries_transient_error_and_sniffs_octet_stream(self) -> None:
        self.assertEqual(DEFAULT_POOL_LIMITS.keepalive_expiry, 15.0)
        self.assertFalse(_ENABLE_HTTP2)
        headers = _build_asset_headers("https://cdn.ymgal.games/cover.webp")
        self.assertNotIn("image/avif", headers["Accept"])

        fresh_flags: list[bool] = []
        attempts_by_path: dict[str, int] = {}

        def _handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            attempts_by_path[path] = attempts_by_path.get(path, 0) + 1
            n = attempts_by_path[path]

            if path == "/flaky-reset.webp":
                if n == 1:
                    raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
                return httpx.Response(
                    200,
                    headers={"content-type": "image/webp"},
                    content=b"RIFF\x20\x00\x00\x00WEBPVP8 ",
                )
            if path == "/flaky-502.jpg":
                if n == 1:
                    return httpx.Response(502, headers={"content-type": "text/plain"}, content=b"bad gateway")
                return httpx.Response(
                    200,
                    headers={"content-type": "image/jpeg"},
                    content=b"\xff\xd8\xff\xe0testjpeg",
                )
            if path == "/octet-webp.bin":
                return httpx.Response(
                    200,
                    headers={"content-type": "application/octet-stream"},
                    content=b"RIFF\x20\x00\x00\x00WEBPVP8 ",
                )
            if path == "/octet-html.bin":
                return httpx.Response(
                    200,
                    headers={"content-type": "application/octet-stream"},
                    content=b"<html><body>not an image</body></html>",
                )
            return httpx.Response(404)

        mock_transport = httpx.MockTransport(_handler)

        def _build_client_spy(**kwargs):
            fresh_flags.append(bool(kwargs.get("fresh_connection", False)))
            return httpx.AsyncClient(transport=mock_transport, follow_redirects=True)

        transport = httpx.ASGITransport(app=app)
        with patch.object(scraper_api, "build_pooled_async_client", side_effect=_build_client_spy):
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. 首跳 RemoteProtocolError 自动以 fresh_connection=True 重试并成功
                r1 = await client.get(
                    "/api/scraper/assets/proxy",
                    params={"url": "https://cdn.ymgal.games/flaky-reset.webp"},
                )
                self.assertEqual(r1.status_code, 200)
                self.assertEqual(r1.headers["content-type"], "image/webp")
                self.assertEqual(attempts_by_path["/flaky-reset.webp"], 2)
                self.assertEqual(fresh_flags[-2:], [False, True])

                # 2. 上游 502 自动重试 1 次后恢复
                r2 = await client.get(
                    "/api/scraper/assets/proxy",
                    params={"url": "https://lain.bgm.tv/flaky-502.jpg"},
                )
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(r2.headers["content-type"], "image/jpeg")
                self.assertEqual(attempts_by_path["/flaky-502.jpg"], 2)

                # 3. application/octet-stream 魔数识别为合法 WebP 放行
                r3 = await client.get(
                    "/api/scraper/assets/proxy",
                    params={"url": "https://cdn.ymgal.games/octet-webp.bin"},
                )
                self.assertEqual(r3.status_code, 200)
                self.assertEqual(r3.headers["content-type"], "image/webp")

                # 4. application/octet-stream 伪装 HTML 仍严格拦截 400
                r4 = await client.get(
                    "/api/scraper/assets/proxy",
                    params={"url": "https://cdn.ymgal.games/octet-html.bin"},
                )
                self.assertEqual(r4.status_code, 400)


class RealPoolConcurrencyAndProxyRegressionTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        clear_scraper_caches()
        _YMGAL_TOKEN_CACHE.clear()
        await close_shared_transports()

    async def asyncTearDown(self) -> None:
        clear_scraper_caches()
        _YMGAL_TOKEN_CACHE.clear()
        await close_shared_transports()

    async def test_pooled_transport_concurrent_aexit_does_not_kill_inflight_sockets(self) -> None:
        """
        真实 TCP HTTP/1.1 并发回归测试（不 mock httpcore）：
        多个协程共享同一 _PooledAsyncHTTPTransport，快请求先退出 async with 绝不得关闭在途慢请求的 socket。
        """

        async def _handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                raw_req = await reader.readuntil(b"\r\n\r\n")
                first_line = raw_req.split(b"\r\n", 1)[0].decode("ascii", errors="ignore")
                path = first_line.split(" ")[1] if len(first_line.split(" ")) >= 2 else "/"
                if path.startswith("/slow"):
                    await asyncio.sleep(0.22)
                    body = f"ok:{path}".encode("utf-8")
                else:
                    await asyncio.sleep(0.01)
                    body = b"ok:/fast"
                header = (
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: text/plain\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    "Connection: keep-alive\r\n"
                    "\r\n"
                ).encode("ascii")
                writer.write(header + body)
                await writer.drain()
            except Exception:
                pass
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

        server = await asyncio.start_server(_handle_conn, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"

        async def _fetch(path: str) -> tuple[str, int, str]:
            async with build_pooled_async_client(proxy_url="", timeout=5.0) as client:
                resp = await client.get(f"{base_url}{path}")
                return path, resp.status_code, resp.text

        try:
            with patch("backend.core.http_client.get_environment_proxies", return_value={}):
                results = await asyncio.gather(
                    _fetch("/fast"),
                    *[_fetch(f"/slow/{i}") for i in range(6)],
                )
            for path, status, text in results:
                self.assertEqual(status, 200, f"{path} failed with status {status}")
                self.assertEqual(text, f"ok:{path}")
        finally:
            server.close()
            await server.wait_closed()

    async def test_pooled_client_inherits_env_proxies_and_supports_socks5_and_normalization(self) -> None:
        self.assertEqual(normalize_proxy_url(""), "")
        self.assertEqual(normalize_proxy_url("127.0.0.1:7890"), "http://127.0.0.1:7890")
        self.assertEqual(normalize_proxy_url("socks://127.0.0.1:7890"), "socks5://127.0.0.1:7890")
        with self.assertRaises(ValueError):
            normalize_proxy_url("ftp://127.0.0.1:21")

        # 验证 socks5 代理可正常构造客户端（依赖 socksio）
        async with build_pooled_async_client(proxy_url="socks5://127.0.0.1:7890") as socks_client:
            self.assertIsNotNone(socks_client._transport)

        env_proxies = {
            "http://": "http://127.0.0.1:7890",
            "https://": "http://127.0.0.1:7890",
            "all://localhost": None,
        }
        with patch("backend.core.http_client.get_environment_proxies", return_value=env_proxies):
            direct_t = get_shared_transport("")
            proxy_t = get_shared_transport("http://127.0.0.1:7890")
            async with build_pooled_async_client(proxy_url="") as c:
                routed_https = c._transport_for_url(httpx.URL("https://api.vndb.org/kana/vn"))
                routed_local = c._transport_for_url(httpx.URL("http://localhost:8000/api/health"))
                self.assertIs(routed_https, proxy_t)
                self.assertIs(routed_local, direct_t)
            # 常规退出后挂载的共享代理传输层仍存活
            self.assertIs(get_shared_transport("http://127.0.0.1:7890"), proxy_t)

    async def test_singleflight_cancel_of_leader_does_not_cancel_second_waiter(self) -> None:
        cache = AsyncTTLCache(max_size=8, ttl=60.0)
        fetch_calls = 0

        async def _slow_fetch() -> list[str]:
            nonlocal fetch_calls
            fetch_calls += 1
            await asyncio.sleep(0.12)
            return ["hit"]

        t1 = asyncio.create_task(cache.get_or_fetch("shared-key", _slow_fetch))
        await asyncio.sleep(0.02)
        t2 = asyncio.create_task(cache.get_or_fetch("shared-key", _slow_fetch))
        await asyncio.sleep(0.02)

        # 领跑调用方 t1 取消（模拟用户快速切源断连），t2 必须照常拿到结果
        t1.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await t1

        res2 = await t2
        self.assertEqual(res2, ["hit"])
        self.assertEqual(fetch_calls, 1)

        # 所有等待方均取消时，底层任务应同步取消且不残留 inflight 条目
        started = asyncio.Event()
        underlying_cancelled = asyncio.Event()

        async def _hang_fetch() -> list[str]:
            started.set()
            try:
                await asyncio.sleep(10.0)
                return ["never"]
            except asyncio.CancelledError:
                underlying_cancelled.set()
                raise

        t3 = asyncio.create_task(cache.get_or_fetch("cancel-all-key", _hang_fetch))
        await started.wait()
        t3.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await t3
        await asyncio.wait_for(underlying_cancelled.wait(), timeout=1.0)

    async def test_bangumi_omits_nsfw_when_allowed_and_falls_back_on_v0_empty(self) -> None:
        captured_payloads: list[dict] = []

        async def _mock_post(_client, url: str, *, json=None, params=None, **_kwargs):
            captured_payloads.append(dict(json or {}))
            return httpx.Response(200, request=httpx.Request("POST", url, params=params), json={"data": []})

        async def _mock_get(_client, url: str, *, params=None, **_kwargs):
            return httpx.Response(
                200,
                request=httpx.Request("GET", url, params=params),
                json={
                    "list": [
                        {
                            "id": 1001,
                            "name": "WHITE ALBUM2",
                            "name_cn": "白色相簿2",
                            "summary": "经典视觉小说",
                            "images": {"large": "https://lain.bgm.tv/pic/cover/l/wa2.jpg"},
                        }
                    ]
                },
            )

        with (
            patch.object(httpx.AsyncClient, "post", new=_mock_post),
            patch.object(httpx.AsyncClient, "get", new=_mock_get),
        ):
            bgm_allow = BangumiScraper(allow_nsfw=True)
            items = await bgm_allow.search("白色相簿", limit=5)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].title, "白色相簿2")
            self.assertNotIn("nsfw", captured_payloads[0]["filter"])

            bgm_safe = BangumiScraper(allow_nsfw=False)
            await bgm_safe.search("白色相簿", limit=5)
            self.assertIs(captured_payloads[1]["filter"].get("nsfw"), False)

    async def test_ymgal_and_scrapers_surface_real_errors_to_manager(self) -> None:
        async def _fail_connect(_client, url: str, **_kwargs):
            raise httpx.ConnectError("connection refused")

        with (
            patch.object(httpx.AsyncClient, "get", new=_fail_connect),
            patch.object(httpx.AsyncClient, "post", new=_fail_connect),
        ):
            mgr = ScraperManager(
                scrapers_override={
                    "vndb": VNDBScraper(),
                    "bangumi": BangumiScraper(),
                    "steam": SteamScraper(),
                    "ymgal": YMGalScraper(),
                }
            )
            res = await mgr.search("白色相簿", limit=8)

        self.assertEqual(res["items"], [])
        for sid in ("vndb", "bangumi", "steam", "ymgal"):
            self.assertIn(sid, res["source_errors"])
            self.assertIn("网络连接失败", res["source_errors"][sid])

    async def test_asset_search_stream_reports_source_errors_when_sources_fail(self) -> None:
        async def _fake_vndb(_asset_type, _query, _scraper):
            raise ScraperRequestError("网络连接失败，请检查网络或代理设置")

        async def _fake_generic(_asset_type, _query, _scraper, source_label):
            if source_label == "YMGal":
                return [
                    AssetCandidate(
                        id="ymgal-ok",
                        url="https://cdn.ymgal.games/ok.webp",
                        thumb_url="https://cdn.ymgal.games/ok.webp",
                        source="YMGal",
                        title="Sakura no Toki",
                    )
                ]
            return []

        async def _fake_empty(*_args, **_kwargs):
            return []

        with (
            patch.object(asset_search_mod, "_fetch_vndb_candidates", new=_fake_vndb),
            patch.object(asset_search_mod, "_fetch_generic_scraper_image_candidates", new=_fake_generic),
            patch.object(asset_search_mod, "_fetch_bangumi_candidates", new=_fake_empty),
            patch.object(asset_search_mod, "_fetch_steam_candidates", new=_fake_empty),
            patch.object(asset_search_mod, "_fetch_touchgal_candidates", new=_fake_empty),
            patch.object(asset_search_mod, "_fetch_sgdb_candidates", return_value=([], [])),
        ):
            events = []
            async for ev in asset_search_mod.search_asset_candidates_stream(
                asset_type="cover",
                query="サクラノ刻",
                source="all",
            ):
                events.append(ev)

        done_ev = [e for e in events if e["event"] == "done"][-1]["data"]
        self.assertEqual(done_ev["count"], 1)
        self.assertIn("vndb", done_ev["source_errors"])
        self.assertIn("网络连接失败", done_ev["source_errors"]["vndb"])


if __name__ == "__main__":
    unittest.main()
