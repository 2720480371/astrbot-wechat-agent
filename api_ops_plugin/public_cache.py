from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable, Iterable


class PublicStatusCache:
    """In-memory 60s TTL cache with asyncio single-flight coalescing and strict output sanitization."""

    def __init__(
        self,
        fetcher: Callable[[], Awaitable[dict[str, Any]]],
        *,
        ttl_seconds: float = 60.0,
        allowlist: Iterable[str] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds 必须大于 0")
        self._fetcher = fetcher
        self._ttl_seconds = float(ttl_seconds)
        self._clock = clock
        self._lock = asyncio.Lock()
        self._inflight: asyncio.Task[dict[str, Any]] | None = None
        self._cached: dict[str, Any] | None = None
        self._expires_at = 0.0
        self._allowlist = self._normalize_allowlist(allowlist)

    @staticmethod
    def _normalize_allowlist(allowlist: Iterable[str] | None) -> tuple[str, ...]:
        if not allowlist:
            return ()
        out: list[str] = []
        seen: set[str] = set()
        for item in allowlist:
            text = str(item or "").strip()
            if text and text not in seen:
                seen.add(text)
                out.append(text)
        return tuple(out)

    def set_allowlist(self, allowlist: Iterable[str] | None) -> None:
        normalized = self._normalize_allowlist(allowlist)
        if normalized != self._allowlist:
            self._allowlist = normalized
            self.invalidate()

    def invalidate(self) -> None:
        self._cached = None
        self._expires_at = 0.0

    def _sanitize(self, raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            return {"online": False, "models": []}
        online = bool(raw.get("online", False))
        raw_models = raw.get("models", [])
        models: list[str] = []
        seen: set[str] = set()
        allowset = set(self._allowlist) if self._allowlist else None
        if isinstance(raw_models, list):
            for entry in raw_models:
                if isinstance(entry, str):
                    name = entry.strip()
                elif isinstance(entry, dict):
                    name = str(entry.get("id") or entry.get("name") or "").strip()
                else:
                    name = ""
                if not name or name in seen:
                    continue
                if allowset is not None and name not in allowset:
                    continue
                seen.add(name)
                models.append(name)
        return {"online": online, "models": models}

    async def _refresh(self) -> dict[str, Any]:
        try:
            raw = await self._fetcher()
            sanitized = self._sanitize(raw)
            self._cached = sanitized
            self._expires_at = self._clock() + self._ttl_seconds
            return {"online": sanitized["online"], "models": list(sanitized["models"])}
        except Exception:
            # Fail safe without leaking upstream internals or poisoning TTL cache.
            return {"online": False, "models": []}
        finally:
            async with self._lock:
                self._inflight = None

    async def get_status(self, *, force_refresh: bool = False) -> dict[str, Any]:
        now = self._clock()
        if not force_refresh and self._cached is not None and now < self._expires_at:
            return {
                "online": bool(self._cached["online"]),
                "models": list(self._cached["models"]),
            }

        async with self._lock:
            now = self._clock()
            if not force_refresh and self._cached is not None and now < self._expires_at:
                return {
                    "online": bool(self._cached["online"]),
                    "models": list(self._cached["models"]),
                }
            if self._inflight is None or self._inflight.done():
                self._inflight = asyncio.create_task(self._refresh())
            task = self._inflight

        result = await asyncio.shield(task)
        return {
            "online": bool(result["online"]),
            "models": list(result["models"]),
        }
