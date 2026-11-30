from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import time
from typing import Any
from urllib.parse import urlparse
import weakref

import httpx
from httpx._utils import get_environment_proxies
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import AppStateSetting

logger = logging.getLogger("tsumugi.core.http_client")

_HAS_H2 = importlib.util.find_spec("h2") is not None
_ENABLE_HTTP2 = _HAS_H2 and os.getenv("TSUMUGI_ENABLE_HTTP2", "").strip().lower() in ("1", "true", "yes")
_SUPPORTED_PROXY_SCHEMES = frozenset({"http", "https", "socks5", "socks5h"})

DEFAULT_POOL_LIMITS = httpx.Limits(
    max_connections=100,
    max_keepalive_connections=30,
    keepalive_expiry=15.0,
)

PROXY_URL_CACHE_TTL_SEC = 30.0


def normalize_proxy_url(proxy_url: str | None) -> str:
    """
    规范化并校验代理地址：
    - 留空返回 ""；
    - 缺失协议头（如 127.0.0.1:7890）自动补齐 http://；
    - 兼容 Windows/环境变量常见的 socks:// 前缀并映射为 socks5://；
    - 仅允许 http / https / socks5 / socks5h 且必须包含合法主机名。
    """
    raw = str(proxy_url or "").strip()
    if not raw:
        return ""
    candidate = raw if "://" in raw else f"http://{raw}"
    parsed = urlparse(candidate)
    scheme = (parsed.scheme or "").lower()
    if scheme == "socks":
        candidate = f"socks5://{candidate[len('socks://'):]}"
        parsed = urlparse(candidate)
        scheme = "socks5"
    if scheme not in _SUPPORTED_PROXY_SCHEMES:
        raise ValueError(
            f"不支持的代理协议 '{scheme or raw}'，请使用 http://、https://、socks5:// 或 socks5h://"
        )
    if not parsed.hostname:
        raise ValueError("代理地址缺少有效主机名，例如 http://127.0.0.1:7890")
    return candidate


def _get_env_proxy_map() -> dict[str, str | None]:
    """
    读取操作系统系统代理（含 Windows 注册表 / macOS 系统代理）及环境变量代理与 NO_PROXY 规则，
    并对每条代理地址做协议归一化（自动跳过无法识别的非 HTTP/SOCKS 条目）。
    """
    try:
        raw_map = get_environment_proxies()
    except Exception as exc:
        logger.debug("Failed to inspect environment/system proxies: %s", exc)
        return {}

    resolved: dict[str, str | None] = {}
    for pattern, raw_url in raw_map.items():
        if raw_url is None:
            resolved[pattern] = None
            continue
        try:
            norm = normalize_proxy_url(raw_url)
        except ValueError as exc:
            logger.debug("Ignoring unsupported env proxy %r=%r: %s", pattern, raw_url, exc)
            continue
        if norm:
            resolved[pattern] = norm
    return resolved


def get_effective_proxy_fingerprint(proxy_url: str = "") -> str:
    """返回当前生效代理路由的稳定指纹（供缓存键隔离直连与系统代理状态）。"""
    raw = (proxy_url or "").strip()
    if raw:
        try:
            return normalize_proxy_url(raw)
        except ValueError:
            return raw
    env_map = _get_env_proxy_map()
    if not env_map:
        return ""
    return ";".join(f"{k}={v or 'DIRECT'}" for k, v in sorted(env_map.items()))


class _PooledAsyncHTTPTransport(httpx.AsyncHTTPTransport):
    """
    共享异步 HTTP 传输层：
    - 同时拦截 AsyncClient.__aexit__() 触发的 __aexit__() 以及手动 aclose()，
      保留底层 TCP/TLS 连接池复用，绝不因单个并发请求退出而强杀其余在途连接；
    - 仅在应用退出或代理配置变更时通过 real_close() 真正关闭连接池。
    """

    async def __aenter__(self) -> "_PooledAsyncHTTPTransport":
        return self

    async def __aexit__(self, exc_type=None, exc_value=None, traceback=None) -> None:
        return None

    async def aclose(self) -> None:  # noqa: D401
        return None

    async def real_close(self) -> None:
        await super().aclose()


# 按 (id(loop), normalized_proxy_url) 索引，避免跨 event loop（尤其是单测多 loop 场景）复用已关闭连接池
_TRANSPORTS: dict[tuple[int, str], tuple[weakref.ref[asyncio.AbstractEventLoop], _PooledAsyncHTTPTransport]] = {}

# 轻量代理地址缓存：key = bind_url_or_id -> (proxy_url, expires_at)
_PROXY_URL_CACHE: dict[str, tuple[str, float]] = {}


def _prune_closed_transports() -> None:
    stale_keys = []
    for key, (loop_ref, _transport) in _TRANSPORTS.items():
        loop = loop_ref()
        if loop is None or loop.is_closed():
            stale_keys.append(key)
    for key in stale_keys:
        _TRANSPORTS.pop(key, None)


def get_shared_transport(proxy_url: str = "") -> _PooledAsyncHTTPTransport | None:
    """获取当前运行中事件循环与代理配置对应的共享传输层；无活跃 loop 时返回 None。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None

    _prune_closed_transports()
    norm_proxy = normalize_proxy_url(proxy_url)
    key = (id(loop), norm_proxy)
    entry = _TRANSPORTS.get(key)
    if entry is not None:
        ref_loop = entry[0]()
        if ref_loop is loop and not loop.is_closed():
            return entry[1]

    transport = _PooledAsyncHTTPTransport(
        proxy=norm_proxy or None,
        limits=DEFAULT_POOL_LIMITS,
        http2=_ENABLE_HTTP2,
        retries=1,
    )
    _TRANSPORTS[key] = (weakref.ref(loop), transport)
    return transport


def build_pooled_async_client(
    *,
    proxy_url: str = "",
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    timeout: float | httpx.Timeout = 8.0,
    follow_redirects: bool = True,
    fresh_connection: bool = False,
) -> httpx.AsyncClient:
    """
    构造复用底层共享连接池的 httpx.AsyncClient；
    - 当应用内 proxy_url 留空时，自动继承操作系统系统代理（Windows/macOS）及环境变量代理与 NO_PROXY 规则；
    - 当 fresh_connection=True 时，构造独立 HTTP/1.1 短连接客户端用于瞬断重试，代理路由规则与池化路径保持一致；
    - 每次调用仍保留独立的 client.headers / cookies / timeout，兼容单测中对 httpx.AsyncClient.get/post 的 mock 校验。
    """
    norm_proxy = normalize_proxy_url(proxy_url)
    timeout_obj = timeout if isinstance(timeout, httpx.Timeout) else httpx.Timeout(timeout)

    if fresh_connection:
        if norm_proxy:
            return httpx.AsyncClient(
                headers=headers,
                cookies=cookies,
                timeout=timeout_obj,
                follow_redirects=follow_redirects,
                proxy=norm_proxy,
                http2=False,
                trust_env=False,
            )
        env_map = _get_env_proxy_map()
        if env_map:
            fresh_mounts: dict[str, httpx.AsyncBaseTransport | None] = {
                pattern: None if p_url is None else httpx.AsyncHTTPTransport(proxy=p_url, http2=False)
                for pattern, p_url in env_map.items()
            }
            return httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(http2=False),
                mounts=fresh_mounts,
                headers=headers,
                cookies=cookies,
                timeout=timeout_obj,
                follow_redirects=follow_redirects,
                trust_env=False,
            )
        return httpx.AsyncClient(
            headers=headers,
            cookies=cookies,
            timeout=timeout_obj,
            follow_redirects=follow_redirects,
            http2=False,
            trust_env=False,
        )

    if norm_proxy:
        transport = get_shared_transport(norm_proxy)
        if transport is not None:
            return httpx.AsyncClient(
                transport=transport,
                headers=headers,
                cookies=cookies,
                timeout=timeout_obj,
                follow_redirects=follow_redirects,
                trust_env=False,
            )
        return httpx.AsyncClient(
            headers=headers,
            cookies=cookies,
            timeout=timeout_obj,
            follow_redirects=follow_redirects,
            proxy=norm_proxy,
            http2=False,
            trust_env=False,
        )

    base_transport = get_shared_transport("")
    if base_transport is not None:
        env_map = _get_env_proxy_map()
        if env_map:
            pooled_mounts: dict[str, httpx.AsyncBaseTransport | None] = {}
            for pattern, p_url in env_map.items():
                if p_url is None:
                    pooled_mounts[pattern] = None
                else:
                    pooled_mounts[pattern] = get_shared_transport(p_url)
            return httpx.AsyncClient(
                transport=base_transport,
                mounts=pooled_mounts,
                headers=headers,
                cookies=cookies,
                timeout=timeout_obj,
                follow_redirects=follow_redirects,
                trust_env=False,
            )
        return httpx.AsyncClient(
            transport=base_transport,
            headers=headers,
            cookies=cookies,
            timeout=timeout_obj,
            follow_redirects=follow_redirects,
            trust_env=False,
        )

    return httpx.AsyncClient(
        headers=headers,
        cookies=cookies,
        timeout=timeout_obj,
        follow_redirects=follow_redirects,
        http2=False,
        trust_env=True,
    )


async def close_shared_transports() -> None:
    """关闭当前事件循环下所有已建立的共享连接池，并清理已关闭循环残留条目。"""
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None

    to_close: list[_PooledAsyncHTTPTransport] = []
    remaining_keys = list(_TRANSPORTS.keys())
    for key in remaining_keys:
        entry = _TRANSPORTS.get(key)
        if entry is None:
            continue
        loop_ref, transport = entry
        loop = loop_ref()
        if loop is None or loop.is_closed():
            _TRANSPORTS.pop(key, None)
        elif current_loop is not None and loop is current_loop:
            _TRANSPORTS.pop(key, None)
            to_close.append(transport)

    for transport in to_close:
        try:
            await transport.real_close()
        except Exception as exc:
            logger.debug("Error closing shared transport: %s", exc)


async def get_cached_proxy_url(db: AsyncSession) -> str:
    """轻量读取全局 proxy_url（带 30 秒内存缓存，按 DB bind 隔离以防测试间串库）。"""
    try:
        bind = db.get_bind()
        cache_key = f"{id(bind)}:{getattr(bind, 'url', '')}"
    except Exception:
        cache_key = "default"

    now = time.monotonic()
    cached = _PROXY_URL_CACHE.get(cache_key)
    if cached is not None and cached[1] > now:
        return cached[0]

    row = await db.get(AppStateSetting, "proxy_url")
    proxy_val = str(row.value or "").strip() if row else ""
    _PROXY_URL_CACHE[cache_key] = (proxy_val, now + PROXY_URL_CACHE_TTL_SEC)
    return proxy_val


def invalidate_proxy_url_cache() -> None:
    _PROXY_URL_CACHE.clear()
    from backend.core.scraper_cache import proxy_image_cache

    proxy_image_cache.clear()
