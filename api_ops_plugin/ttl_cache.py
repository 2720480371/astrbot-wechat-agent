from __future__ import annotations

import asyncio
from dataclasses import dataclass
import re
import time
from typing import Any, Awaitable, Callable


_HTTP_STATUS_RE = re.compile(r"\bHTTP\s+(\d{3})\b")


@dataclass(frozen=True)
class CacheFetchResult:
    value: Any
    from_cache: bool
    is_stale: bool
    age_seconds: float


@dataclass
class _CacheEntry:
    value: Any
    fetched_at: float
    fresh_until: float
    stale_until: float


def is_transient_read_error(exc: BaseException) -> bool:
    """Return True only for transient upstream/network errors safe to retry on GET."""
    name = type(exc).__name__
    if name in {"CircuitOpenError", "ClientAuthError", "ValueError"}:
        return False
    msg = str(exc)
    m = _HTTP_STATUS_RE.search(msg)
    if m:
        status = int(m.group(1))
        return status in {408, 429, 500, 502, 503, 504}
    lowered = msg.lower()
    return any(
        tok in lowered
        for tok in ("超时", "timeout", "网络请求失败", "connection", "reset", "temporarily", "eof")
    )


class AsyncResourceCache:
    """Thread/async single-flight cache with stale-while-error fallback & bounded GET retry."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        retry_delay: float = 0.25,
    ) -> None:
        self._clock = clock
        self._retry_delay = max(0.0, float(retry_delay))
        self._lock = asyncio.Lock()
        self._entries: dict[str, _CacheEntry] = {}
        self._inflight: dict[str, asyncio.Task[Any]] = {}

    def invalidate(self, prefix: str = "") -> int:
        if not prefix:
            cnt = len(self._entries)
            self._entries.clear()
            return cnt
        keys = [k for k in self._entries if k.startswith(prefix)]
        for k in keys:
            self._entries.pop(k, None)
        return len(keys)

    async def _execute_with_retry(
        self,
        fetcher: Callable[[], Awaitable[Any]],
        *,
        retry_transient: bool,
    ) -> Any:
        try:
            return await fetcher()
        except Exception as exc:
            if not retry_transient or not is_transient_read_error(exc):
                raise
            if self._retry_delay > 0:
                await asyncio.sleep(self._retry_delay)
            return await fetcher()

    async def get_or_fetch(
        self,
        key: str,
        fetcher: Callable[[], Awaitable[Any]],
        *,
        ttl_seconds: float,
        stale_ttl_seconds: float = 600.0,
        force_refresh: bool = False,
        retry_transient: bool = True,
    ) -> CacheFetchResult:
        now = self._clock()
        if not force_refresh:
            entry = self._entries.get(key)
            if entry is not None and now < entry.fresh_until:
                return CacheFetchResult(
                    value=entry.value,
                    from_cache=True,
                    is_stale=False,
                    age_seconds=max(0.0, now - entry.fetched_at),
                )

        is_owner = False
        async with self._lock:
            now = self._clock()
            if not force_refresh:
                entry = self._entries.get(key)
                if entry is not None and now < entry.fresh_until:
                    return CacheFetchResult(
                        value=entry.value,
                        from_cache=True,
                        is_stale=False,
                        age_seconds=max(0.0, now - entry.fetched_at),
                    )
            task = self._inflight.get(key)
            if task is None or task.done():
                task = asyncio.create_task(
                    self._execute_with_retry(fetcher, retry_transient=retry_transient)
                )
                self._inflight[key] = task
                is_owner = True

        try:
            value = await asyncio.shield(task)
            done_at = self._clock()
            if is_owner:
                self._entries[key] = _CacheEntry(
                    value=value,
                    fetched_at=done_at,
                    fresh_until=done_at + max(0.0, float(ttl_seconds)),
                    stale_until=done_at + max(float(ttl_seconds), float(stale_ttl_seconds)),
                )
            return CacheFetchResult(value=value, from_cache=False, is_stale=False, age_seconds=0.0)
        except Exception:
            fallback = self._entries.get(key)
            err_now = self._clock()
            if fallback is not None and err_now < fallback.stale_until:
                return CacheFetchResult(
                    value=fallback.value,
                    from_cache=True,
                    is_stale=True,
                    age_seconds=max(0.0, err_now - fallback.fetched_at),
                )
            raise
        finally:
            if is_owner:
                async with self._lock:
                    if self._inflight.get(key) is task:
                        self._inflight.pop(key, None)
