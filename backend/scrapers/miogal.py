from __future__ import annotations

import html
import ipaddress
import json
import logging
import re
import time
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from backend.scrapers.base import (
    BaseScraper,
    ScraperGameDetail,
    ScraperRequestError,
    ScraperSearchResult,
    clean_scraped_tags,
    format_scraper_error_zh,
    normalize_external_ids,
    normalize_search_text,
    split_entity_names,
)

logger = logging.getLogger("tsumugi.scrapers.miogal")

DEFAULT_MIOGAL_BASE_URL = "https://gal.games"
DEFAULT_MIOGAL_API_BASE_URL = "https://api.gal.games/v1"
MIOGAL_ACCEPT_HEADER = "application/vnd.api+json"

_MIOGAL_URL_RE = re.compile(
    r"https?://(?:www\.)?gal\.games/games/(\d+)(?:[/?#]|$)",
    re.IGNORECASE,
)
_MIOGAL_PREFIX_RE = re.compile(
    r"^(?:miogal|mio|galgames)[:/#\s-]?(?:games/)?(\d+)$",
    re.IGNORECASE,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_META_TAG_RE = re.compile(
    r'<meta\s+[^>]*?(?:property|name)=["\']([^"\']+)["\'][^>]*?content=["\']([^"\']*)["\']',
    re.IGNORECASE,
)
_META_TAG_REV_RE = re.compile(
    r'<meta\s+[^>]*?content=["\']([^"\']*)["\'][^>]*?(?:property|name)=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_DATE_RE = re.compile(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})")
_SRCSET_WIDTH_RE = re.compile(r"^(\d+)[wW]$")

_TAG_CATEGORY_ORDER: dict[str, int] = {
    "theme": 0,
    "plot": 1,
    "gameplay": 2,
    "character": 3,
    "adult": 4,
}


def _is_local_or_ip_host(hostname: str) -> bool:
    low = (hostname or "").strip().lower()
    if not low or low == "localhost" or low.endswith(".local"):
        return True
    try:
        ipaddress.ip_address(low.strip("[]"))
        return True
    except ValueError:
        return False


def resolve_miogal_endpoints(
    base_url: str = DEFAULT_MIOGAL_BASE_URL,
    api_base_url: str = "",
) -> tuple[str, str]:
    """
    将站点地址解析为 (web_base_url, api_base_url)：
    - 默认 https://gal.games -> (https://gal.games, https://api.gal.games/v1)
    - 若传入 https://api.gal.games/v1 或含 /v1 的 API 地址，自动推导对应 web/api 基址
    - 若传入自定义镜像域名（如 https://mirror.example.com），自动推导 https://api.mirror.example.com/v1
    - 若传入本机或 IP 代理地址（如 http://127.0.0.1:8080），直接拼装 {base}/v1
    """
    cleaned_web = (base_url or "").strip().rstrip("/") or DEFAULT_MIOGAL_BASE_URL
    cleaned_api = (api_base_url or "").strip().rstrip("/")
    if cleaned_api:
        return cleaned_web, cleaned_api

    parsed = urlparse(cleaned_web)
    scheme = parsed.scheme or "https"
    netloc = parsed.netloc
    hostname = (parsed.hostname or "").lower()
    path = (parsed.path or "").rstrip("/")

    if not netloc:
        return DEFAULT_MIOGAL_BASE_URL, DEFAULT_MIOGAL_API_BASE_URL

    if hostname in ("gal.games", "www.gal.games"):
        return DEFAULT_MIOGAL_BASE_URL, DEFAULT_MIOGAL_API_BASE_URL

    if hostname == "api.gal.games":
        api_root = f"{scheme}://{netloc}{path or '/v1'}"
        return DEFAULT_MIOGAL_BASE_URL, api_root.rstrip("/")

    if path.endswith("/v1") or hostname.startswith("api."):
        api_root = f"{scheme}://{netloc}{path}" if path.endswith("/v1") else f"{scheme}://{netloc}{path}/v1"
        web_host = netloc[4:] if netloc.lower().startswith("api.") else netloc
        web_path = path[:-3] if path.endswith("/v1") else path
        return f"{scheme}://{web_host}{web_path}".rstrip("/"), api_root.rstrip("/")

    if _is_local_or_ip_host(hostname):
        return cleaned_web, f"{cleaned_web}/v1"

    bare_netloc = netloc[4:] if netloc.lower().startswith("www.") else netloc
    return cleaned_web, f"{scheme}://api.{bare_netloc}/v1"


def _clean_text(raw: Any) -> str:
    if not raw:
        return ""
    text = str(raw)
    text = text.replace("<br>", "\n").replace("<br/>", "\n").replace("<br />", "\n")
    text = _HTML_TAG_RE.sub("", text)
    text = html.unescape(text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _normalize_date(raw: Any) -> str:
    if not raw:
        return ""
    s = str(raw).strip()
    m = _DATE_RE.search(s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return s[:10] if len(s) >= 10 and s[4] == "-" else s


def _split_title_variants(chinese_name: Any, original_title: Any, fallback_id: str) -> tuple[str, str, list[str]]:
    """
    拆分 MioGal 中常见的 `CLANNAD | 克兰纳德` 双译名标题，同时保留次要译名进入 aliases。
    """
    zh_raw = str(chinese_name or "").strip()
    orig_raw = str(original_title or "").strip()

    extra_aliases: list[str] = []
    if " | " in zh_raw:
        parts = [p.strip() for p in zh_raw.split(" | ") if p.strip()]
        primary = parts[0] if parts else zh_raw
        extra_aliases.extend(parts[1:])
    else:
        primary = zh_raw

    if not primary:
        primary = orig_raw or fallback_id

    original = orig_raw if (orig_raw and orig_raw != primary) else ""
    dedup_aliases: list[str] = []
    for cand in extra_aliases:
        if cand and cand != primary and cand != original and cand not in dedup_aliases:
            dedup_aliases.append(cand)
    return primary, original, dedup_aliases


def _pick_best_srcset_url(srcset: Any, fallback_url: Any = "") -> str:
    """从 imgproxy srcSet（如 240w ... 1280w）挑选最高分辨率图片地址。"""
    best_url = ""
    best_width = -1
    if isinstance(srcset, str) and srcset.strip():
        for entry in srcset.split(","):
            tokens = entry.strip().split()
            if not tokens:
                continue
            cand_url = tokens[0].strip()
            if not cand_url:
                continue
            width = 0
            if len(tokens) >= 2:
                m = _SRCSET_WIDTH_RE.match(tokens[1].strip())
                if m:
                    width = int(m.group(1))
            if width > best_width:
                best_width = width
                best_url = cand_url
    return best_url or str(fallback_url or "").strip()


def _parse_organizations(raw_orgs: Any) -> tuple[list[str], list[str]]:
    """兼容搜索列表（平铺 name）与详情接口（嵌套 organization.name）的会社角色解析。"""
    developers: list[str] = []
    publishers: list[str] = []
    if not isinstance(raw_orgs, list):
        return developers, publishers

    for entry in raw_orgs:
        if not isinstance(entry, dict):
            continue
        org_obj = entry.get("organization") if isinstance(entry.get("organization"), dict) else entry
        name = str(org_obj.get("name") or "").strip()
        if not name:
            continue
        roles_raw = entry.get("roles")
        roles = [str(r).strip().lower() for r in roles_raw if r] if isinstance(roles_raw, list) else []
        if not roles or "developer" in roles:
            developers.extend(split_entity_names(name))
        if "publisher" in roles:
            publishers.extend(split_entity_names(name))

    return list(dict.fromkeys(developers)), list(dict.fromkeys(publishers))


class MioGalScraper(BaseScraper):
    """澪 Galgame（https://gal.games）元数据刮削器：基于 JSON:API v1，支持链接直查与高清封面/截图拉取"""

    source_id = "miogal"
    source_name = "MIOGAL"
    display_name = "MioGal 澪 Galgame"
    requires_api_key = False
    categories = ("galgame",)
    default_timeout = 8.0

    def __init__(
        self,
        proxy_url: str = "",
        api_key: str = "",
        allow_nsfw: bool = True,
        base_url: str = DEFAULT_MIOGAL_BASE_URL,
        api_base_url: str = "",
        timeout: float | None = None,
    ) -> None:
        super().__init__(
            proxy_url=proxy_url,
            api_key=api_key,
            allow_nsfw=allow_nsfw,
            timeout=timeout,
        )
        web_base, resolved_api = resolve_miogal_endpoints(base_url, api_base_url)
        self.base_url = web_base
        self.api_base_url = resolved_api

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": MIOGAL_ACCEPT_HEADER,
            "Origin": self.base_url,
            "Referer": f"{self.base_url}/",
        }

    def _resolve_url(self, raw: Any) -> str:
        s = str(raw or "").strip()
        if not s:
            return ""
        if s.startswith("//"):
            return f"https:{s}"
        if s.startswith(("http://", "https://")):
            return s
        return urljoin(f"{self.base_url}/", s.lstrip("/"))

    def parse_direct_id(self, query: str) -> str | None:
        raw = (query or "").strip()
        if not raw:
            return None
        m = _MIOGAL_URL_RE.search(raw)
        if m:
            return m.group(1)
        m2 = _MIOGAL_PREFIX_RE.match(raw)
        if m2:
            return m2.group(1)
        if self.base_url and raw.lower().startswith(self.base_url.lower()):
            m_custom = re.search(r"/games/(\d+)(?:[/?#]|$)", raw, re.IGNORECASE)
            if m_custom:
                return m_custom.group(1)
        return None

    def _parse_attributes(
        self,
        attrs: dict[str, Any],
        *,
        fallback_id: str = "",
        as_detail: bool = False,
    ) -> ScraperGameDetail:
        gid = str(attrs.get("id") or fallback_id or "").strip()
        title, original_title, split_aliases = _split_title_variants(
            attrs.get("chineseName"),
            attrs.get("originalTitle"),
            gid,
        )

        aliases: list[str] = list(split_aliases)
        raw_aliases = attrs.get("aliases") or []
        if isinstance(raw_aliases, list):
            for item in raw_aliases:
                s = str(item or "").strip()
                if s and s != title and s != original_title and s not in aliases:
                    aliases.append(s)

        developers, publishers = _parse_organizations(attrs.get("organizations"))
        release_date = _normalize_date(attrs.get("releaseDate"))
        description = _clean_text(attrs.get("content") or attrs.get("summary") or "")

        # 标签解析：优先题材/剧情/玩法/角色标签，避免过量细节或成人标签占满配额
        raw_tags = attrs.get("tags") or []
        categorized_tags: list[tuple[int, int, str, str]] = []
        raw_tag_names: set[str] = set()
        has_adult_category_tag = False
        if isinstance(raw_tags, list):
            for idx, item in enumerate(raw_tags):
                if isinstance(item, dict):
                    t_name = str(item.get("name") or "").strip()
                    cat_obj = item.get("category")
                    cat_key = str(cat_obj.get("key") if isinstance(cat_obj, dict) else "").strip().lower()
                else:
                    t_name = str(item or "").strip()
                    cat_key = ""
                if not t_name:
                    continue
                raw_tag_names.add(t_name)
                if cat_key == "adult" and t_name != "无色情内容":
                    has_adult_category_tag = True
                if not self.allow_nsfw and cat_key == "adult":
                    continue
                order_rank = _TAG_CATEGORY_ORDER.get(cat_key, 3)
                categorized_tags.append((order_rank, idx, t_name, cat_key))

        categorized_tags.sort(key=lambda x: (x[0], x[1]))
        cleaned_tags = clean_scraped_tags(
            [t_name for _, _, t_name, _ in categorized_tags],
            title=title,
            sub_title=original_title,
            developer=", ".join(developers),
            publisher=", ".join(publishers),
        )

        # 内容分级判定：兼容 MioGal 部分全年龄条目被默认标成 r18 但明确携带「无色情内容」标签的情况
        content_rating = str(attrs.get("contentRating") or "").strip().lower()
        if content_rating in ("all_ages", "all-ages", "allages", "general"):
            is_nsfw = False
        elif content_rating in ("r18", "adult", "nsfw", "18+"):
            is_nsfw = not ("无色情内容" in raw_tag_names and not has_adult_category_tag)
        else:
            is_nsfw = has_adult_category_tag

        cover_url = self._resolve_url(
            _pick_best_srcset_url(attrs.get("coverSrcSet"), attrs.get("coverUrl"))
        )

        # 详情预览图提取：按 sortOrder 排序，挑最高清 w1280 作为 screenshots，并将首张横屏图作为 background_url
        screenshots: list[str] = []
        background_url = ""
        raw_previews = attrs.get("previews") or []
        if isinstance(raw_previews, list) and raw_previews:
            sorted_previews = sorted(
                [p for p in raw_previews if isinstance(p, dict)],
                key=lambda p: (
                    p.get("sortOrder") if isinstance(p.get("sortOrder"), (int, float)) else 9999
                ),
            )
            first_any = ""
            for p in sorted_previews:
                p_url = self._resolve_url(_pick_best_srcset_url(p.get("srcSet"), p.get("url")))
                if not p_url:
                    continue
                if p_url not in screenshots:
                    screenshots.append(p_url)
                if not first_any:
                    first_any = p_url
                w = p.get("imageWidth")
                h = p.get("imageHeight")
                if not background_url and isinstance(w, (int, float)) and isinstance(h, (int, float)) and w >= h:
                    background_url = p_url
                if len(screenshots) >= 12:
                    break
            if not background_url:
                background_url = first_any

        if not self.allow_nsfw and is_nsfw:
            cover_url = ""
            background_url = ""
            screenshots = []

        ext = normalize_external_ids({"miogal": gid} if gid else {})
        model_cls = ScraperGameDetail if as_detail else ScraperSearchResult
        return model_cls(
            source=self.source_id,
            source_id=gid,
            source_url=f"{self.base_url}/games/{gid}" if gid else f"{self.base_url}/games",
            title=title or gid,
            original_title=original_title,
            aliases=aliases,
            developers=developers,
            publishers=publishers,
            release_date=release_date,
            description=description,
            tags=cleaned_tags,
            cover_url=cover_url,
            background_url=background_url,
            external_ids=ext,
            is_nsfw=is_nsfw,
            screenshots=screenshots[:12],
        )

    @staticmethod
    def _extract_jsonapi_list(payload: Any) -> list[tuple[str, dict[str, Any]]]:
        if not isinstance(payload, dict):
            return []
        data = payload.get("data")
        if not isinstance(data, list):
            return []
        out: list[tuple[str, dict[str, Any]]] = []
        for row in data:
            if not isinstance(row, dict):
                continue
            attrs = row.get("attributes")
            if isinstance(attrs, dict):
                out.append((str(row.get("id") or attrs.get("id") or "").strip(), attrs))
        return out

    @staticmethod
    def _extract_jsonapi_object(payload: Any) -> tuple[str, dict[str, Any]] | None:
        if not isinstance(payload, dict):
            return None
        data = payload.get("data")
        if not isinstance(data, dict):
            return None
        attrs = data.get("attributes")
        if not isinstance(attrs, dict):
            return None
        return str(data.get("id") or attrs.get("id") or "").strip(), attrs

    @staticmethod
    def _search_rank_tuple(
        q_norm: str,
        item: ScraperSearchResult,
        matched_fields: list[str],
        raw_index: int,
    ) -> tuple[int, int]:
        """
        补偿上游 /v1/games 默认按 latest 排序且包含正文 content 匹配噪声的问题：
        优先把标题直接命中与 matchedFields 含 title 的条目排到前列，再交给 manager 精确打分。
        """
        fields_low = {str(f).strip().lower() for f in (matched_fields or []) if f}
        title_norms = [
            normalize_search_text(t)
            for t in (item.title, item.original_title, *(item.aliases or []))
            if t
        ]
        if q_norm and any(tn == q_norm for tn in title_norms):
            tier = 0
        elif q_norm and any(q_norm in tn or (len(tn) >= 3 and tn in q_norm) for tn in title_norms):
            tier = 1
        elif "title" in fields_low:
            tier = 2
        elif fields_low & {"organization", "tag"}:
            tier = 3
        else:
            tier = 4
        return tier, raw_index

    def _parse_html_fallback(self, html_text: str, gid: str) -> ScraperGameDetail | None:
        for m in re.finditer(
            r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
            html_text,
            re.IGNORECASE | re.DOTALL,
        ):
            try:
                ld = json.loads(m.group(1))
            except Exception:
                continue
            if isinstance(ld, dict) and ld.get("name"):
                rating_raw = str(ld.get("contentRating") or "").strip()
                content_rating = (
                    "all_ages"
                    if ("全年龄" in rating_raw or rating_raw.lower() == "all_ages")
                    else ("r18" if "18" in rating_raw.lower() else "")
                )
                return self._parse_attributes(
                    {
                        "id": gid,
                        "chineseName": ld.get("name"),
                        "summary": ld.get("description", ""),
                        "coverUrl": ld.get("image", ""),
                        "releaseDate": ld.get("datePublished", ""),
                        "contentRating": content_rating,
                    },
                    fallback_id=gid,
                    as_detail=True,
                )

        metas: dict[str, str] = {}
        for m in _META_TAG_RE.finditer(html_text):
            metas[m.group(1).strip().lower()] = html.unescape(m.group(2).strip())
        for m in _META_TAG_REV_RE.finditer(html_text):
            metas.setdefault(m.group(2).strip().lower(), html.unescape(m.group(1).strip()))

        title = metas.get("og:title") or metas.get("twitter:title") or ""
        if not title:
            tm = _TITLE_TAG_RE.search(html_text)
            if tm:
                title = html.unescape(tm.group(1).strip())
        title = re.sub(r"\s*[|｜\-–—]\s*澪\s*Galgame.*$", "", title, flags=re.IGNORECASE).strip()
        if not title:
            return None

        desc = metas.get("og:description") or metas.get("description") or ""
        img = self._resolve_url(metas.get("og:image") or metas.get("twitter:image") or "")
        is_nsfw = metas.get("rating", "").lower() == "adult"
        if not self.allow_nsfw and is_nsfw:
            img = ""

        return ScraperGameDetail(
            source=self.source_id,
            source_id=gid,
            source_url=f"{self.base_url}/games/{gid}",
            title=title,
            description=_clean_text(desc),
            cover_url=img,
            external_ids=normalize_external_ids({"miogal": gid}),
            is_nsfw=is_nsfw,
        )

    async def search(self, query: str, limit: int = 8) -> list[ScraperSearchResult]:
        q = (query or "").strip()
        if not q:
            return []

        direct_id = self.parse_direct_id(q)
        if direct_id:
            detail = await self.get_detail(direct_id)
            return [detail] if detail else []

        capped = max(1, min(int(limit), 25))
        # 上游 /v1/games 默认按 latest 排序且含简介正文命中，适度放大单页采样数避免高相关老作被挤出首页
        fetch_size = min(50, max(capped * 3, 24))
        params = {
            "q": q[:100],
            "page": 1,
            "pageSize": fetch_size,
        }

        async with self._build_client(headers=self._headers()) as client:
            try:
                resp = await client.get(f"{self.api_base_url}/games", params=params)
                if resp.status_code in (401, 403):
                    raise ScraperRequestError(f"访问受限或触发风控 (HTTP {resp.status_code})")
                if resp.status_code == 429:
                    raise ScraperRequestError("请求过于频繁，触发限流 (HTTP 429)")
                if resp.status_code >= 500:
                    raise ScraperRequestError(f"上游服务异常 (HTTP {resp.status_code})")
                if resp.status_code != 200:
                    logger.debug("MioGal search returned HTTP %s for %r", resp.status_code, q)
                    return []

                rows = self._extract_jsonapi_list(resp.json())
                if not rows:
                    return []

                q_norm = normalize_search_text(q)
                ranked_candidates: list[tuple[tuple[int, int], ScraperSearchResult]] = []
                for idx, (row_id, attrs) in enumerate(rows):
                    parsed = self._parse_attributes(attrs, fallback_id=row_id, as_detail=False)
                    if not self.allow_nsfw and parsed.is_nsfw:
                        continue
                    matched_fields = attrs.get("matchedFields") if isinstance(attrs.get("matchedFields"), list) else []
                    rank_key = self._search_rank_tuple(q_norm, parsed, matched_fields, idx)
                    ranked_candidates.append((rank_key, parsed))

                ranked_candidates.sort(key=lambda pair: pair[0])
                return [item for _, item in ranked_candidates[:capped]]
            except ScraperRequestError:
                raise
            except Exception as exc:
                logger.warning("MioGal search failed for %r: %r", q, exc)
                raise ScraperRequestError(format_scraper_error_zh(exc)) from exc

    async def get_detail(self, source_id: str) -> ScraperGameDetail | None:
        raw_id = (source_id or "").strip()
        parsed_id = self.parse_direct_id(raw_id) or raw_id
        gid = re.sub(r"[^0-9]", "", parsed_id) if parsed_id else ""
        if not gid:
            return None

        async with self._build_client(headers=self._headers()) as client:
            try:
                resp = await client.get(f"{self.api_base_url}/games/{gid}")
                if resp.status_code == 404:
                    return None
                if resp.status_code == 200:
                    extracted = self._extract_jsonapi_object(resp.json())
                    if extracted is not None:
                        row_id, attrs = extracted
                        return self._parse_attributes(attrs, fallback_id=row_id or gid, as_detail=True)
            except Exception as exc:
                logger.debug("MioGal detail API failed for %s: %s", gid, exc)

            # JSON-LD / Meta HTML 兜底解析（兼容 API 临时异常或镜像页直查）
            try:
                page_url = f"{self.base_url}/games/{gid}"
                resp = await client.get(page_url, headers={"Accept": "text/html,application/xhtml+xml"})
                if resp.status_code == 200 and resp.text:
                    return self._parse_html_fallback(resp.text, gid)
            except Exception as exc:
                logger.debug("MioGal HTML fallback failed for %s: %s", gid, exc)

        return None

    async def test_connection(self, timeout: float = 6.0) -> dict[str, Any]:
        t0 = time.monotonic()
        per_req_timeout = max(2.0, min(float(timeout), 6.0))
        try:
            async with self._build_client(headers=self._headers(), timeout=per_req_timeout) as client:
                resp = await client.get(
                    f"{self.api_base_url}/games",
                    params={"q": "CLANNAD", "page": 1, "pageSize": 1},
                )
                elapsed = int((time.monotonic() - t0) * 1000)
                if resp.status_code in (401, 403):
                    return {
                        "ok": False,
                        "source": self.source_id,
                        "latency_ms": elapsed,
                        "detail": f"站点拒绝访问或触发风控 (HTTP {resp.status_code})",
                    }
                if resp.status_code == 429:
                    return {
                        "ok": False,
                        "source": self.source_id,
                        "latency_ms": elapsed,
                        "detail": "请求过于频繁，触发限流 (HTTP 429)",
                    }
                if resp.status_code == 200:
                    rows = self._extract_jsonapi_list(resp.json())
                    return {
                        "ok": True,
                        "source": self.source_id,
                        "latency_ms": elapsed,
                        "sample_count": len(rows),
                        "detail": f"连接正常 ({elapsed}ms)",
                    }
                return {
                    "ok": False,
                    "source": self.source_id,
                    "latency_ms": elapsed,
                    "detail": f"接口返回异常 (HTTP {resp.status_code})",
                }
        except httpx.TimeoutException:
            elapsed = int((time.monotonic() - t0) * 1000)
            return {
                "ok": False,
                "source": self.source_id,
                "latency_ms": elapsed,
                "detail": f"连接超时 (>{timeout:.0f}s)",
            }
        except Exception as exc:
            elapsed = int((time.monotonic() - t0) * 1000)
            return {
                "ok": False,
                "source": self.source_id,
                "latency_ms": elapsed,
                "detail": f"连接失败: {exc}",
            }
