from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import re
import ssl
import time
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

import aiohttp

if __package__:
    from .security import NewApiCredentials, Sub2ApiCredentials, redact_secrets
else:
    from security import NewApiCredentials, Sub2ApiCredentials, redact_secrets


USER_AGENT = "AstrBot-WeChat-ApiOps/1.0"
DEFAULT_READ_TIMEOUT = 10.0
DEFAULT_HEALTH_TIMEOUT = 20.0
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class ApiOpsClientError(RuntimeError):
    """Base error for Sub2API / New API client failures."""


class CircuitOpenError(ApiOpsClientError):
    """Raised when the circuit breaker is open."""


class ClientAuthError(ApiOpsClientError):
    """Raised when required authentication or dual-slot key configuration is missing."""


class CircuitBreaker:
    """Thread/async-compatible fast circuit breaker (closed -> open -> half_open -> closed)."""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        recovery_timeout: float = 30.0,
        half_open_lease_timeout: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold 必须 >= 1")
        if recovery_timeout <= 0:
            raise ValueError("recovery_timeout 必须 > 0")
        if half_open_lease_timeout is not None and half_open_lease_timeout <= 0:
            raise ValueError("half_open_lease_timeout 必须 > 0")
        self._failure_threshold = int(failure_threshold)
        self._recovery_timeout = float(recovery_timeout)
        self._half_open_lease_timeout = (
            float(half_open_lease_timeout) if half_open_lease_timeout is not None else None
        )
        self._clock = clock
        self._state = "closed"
        self._failure_count = 0
        self._opened_at = 0.0
        self._half_open_in_flight = False
        self._half_open_started_at = 0.0

    @property
    def state(self) -> str:
        if self._state == "open" and (self._clock() - self._opened_at) >= self._recovery_timeout:
            return "half_open"
        return self._state

    @property
    def failure_count(self) -> int:
        return self._failure_count

    def before_call(self) -> None:
        now = self._clock()
        if self._state == "open":
            if (now - self._opened_at) >= self._recovery_timeout:
                self._state = "half_open"
                self._half_open_in_flight = False
            else:
                raise CircuitOpenError("熔断器已开启，上游服务暂不可用，请稍后重试。")

        if self._state == "half_open":
            if self._half_open_in_flight:
                if (
                    self._half_open_lease_timeout is not None
                    and (now - self._half_open_started_at) >= self._half_open_lease_timeout
                ):
                    self._half_open_in_flight = False
                else:
                    raise CircuitOpenError("熔断器处于半开探测中，请稍候。")
            self._half_open_in_flight = True
            self._half_open_started_at = now

    def release_half_open(self) -> None:
        if self._state == "half_open":
            self._half_open_in_flight = False

    record_cancel = release_half_open

    def record_success(self) -> None:
        self._state = "closed"
        self._failure_count = 0
        self._half_open_in_flight = False

    def record_failure(self) -> None:
        self._half_open_in_flight = False
        if self._state == "half_open":
            self._state = "open"
            self._opened_at = self._clock()
            return
        self._failure_count += 1
        if self._failure_count >= self._failure_threshold:
            self._state = "open"
            self._opened_at = self._clock()


def _validate_base_url(base_url: str, *, allow_insecure_http_for_tests: bool) -> str:
    cleaned = str(base_url or "").strip().rstrip("/")
    parsed = urlparse(cleaned)
    if not cleaned or not parsed.netloc:
        raise ValueError("base_url 无效")
    if parsed.scheme == "https":
        return cleaned
    if allow_insecure_http_for_tests and parsed.scheme == "http":
        return cleaned
    raise ValueError("仅允许使用 https:// 上游地址")


def _validate_segment(value: str | int, *, label: str) -> str:
    text = str(value if value is not None else "").strip()
    if not text or not _SAFE_SEGMENT_RE.fullmatch(text) or text in {".", ".."} or ".." in text:
        raise ValueError(f"{label} 格式无效")
    return text


def _resolve_recharge_user(payload: dict[str, Any], identity: str, *, site_name: str) -> dict[str, Any] | None:
    target = str(identity or "").strip()
    if not target:
        return None

    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return None

    total = data.get("total", payload.get("total"))
    if len(items) >= 100 or total is not None and int(total) > len(items):
        raise ApiOpsClientError(f"{site_name} 用户搜索结果达到 100 条或 total 超出返回窗口，无法证明唯一命中")

    target_email = target.casefold()
    matches = [
        user
        for user in items
        if isinstance(user, dict)
        and (
            str(user.get("username") or "").strip() == target
            or str(user.get("email") or "").strip().casefold() == target_email
        )
    ]
    if len(matches) <= 1:
        return matches[0] if matches else None

    user_ids: set[str] = set()
    for user in matches:
        user_id = str(user.get("id") or "").strip()
        if not user_id:
            raise ApiOpsClientError(f"{site_name} 精确匹配用户缺少 id，拒绝返回非唯一用户")
        user_ids.add(user_id)
    if len(user_ids) > 1:
        raise ApiOpsClientError(f"{site_name} 用户名或登录邮箱存在多个精确匹配，拒绝返回非唯一用户")
    return matches[0]


@dataclass(frozen=True)
class HttpResult:
    status: int
    data: dict[str, Any]


class _BaseAsyncClient:
    def __init__(
        self,
        *,
        name: str,
        base_url: str,
        read_timeout: float = DEFAULT_READ_TIMEOUT,
        health_timeout: float = DEFAULT_HEALTH_TIMEOUT,
        circuit_breaker: CircuitBreaker | None = None,
        ssl_context: ssl.SSLContext | None = None,
        session: aiohttp.ClientSession | None = None,
        extra_secrets: Iterable[str] = (),
        allow_insecure_http_for_tests: bool = False,
    ) -> None:
        self._name = name
        self._base_url = _validate_base_url(
            base_url,
            allow_insecure_http_for_tests=allow_insecure_http_for_tests,
        )
        self._read_timeout = float(read_timeout)
        self._health_timeout = float(health_timeout)
        self._breaker = circuit_breaker or CircuitBreaker()
        self._ssl_context = ssl_context
        self._external_session = session
        self._owned_session: aiohttp.ClientSession | None = None
        self._extra_secrets = tuple(str(x) for x in extra_secrets if x)

    @property
    def breaker(self) -> CircuitBreaker:
        return self._breaker

    def _redact(self, text: str) -> str:
        return redact_secrets(text, extra_secrets=self._extra_secrets)

    def _get_session(self) -> aiohttp.ClientSession:
        if self._external_session is not None:
            return self._external_session
        if self._owned_session is None or self._owned_session.closed:
            connector = aiohttp.TCPConnector(
                ssl=self._ssl_context,
                limit=24,
                limit_per_host=12,
                ttl_dns_cache=300,
                keepalive_timeout=60,
                enable_cleanup_closed=True,
            )
            self._owned_session = aiohttp.ClientSession(
                trust_env=False,
                connector=connector,
            )
        return self._owned_session

    async def close(self) -> None:
        if self._owned_session is not None and not self._owned_session.closed:
            await self._owned_session.close()
        self._owned_session = None

    def _build_url(self, path: str) -> str:
        return f"{self._base_url}/{path.lstrip('/')}"

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str],
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        # Never auto-retry mutations or non-idempotent requests.
        self._breaker.before_call()
        settled = False
        try:
            effective_timeout = self._read_timeout if timeout is None else float(timeout)
            request_headers = {
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
                **headers,
            }
            client_timeout = aiohttp.ClientTimeout(total=effective_timeout)
            session = self._get_session()
            request_kwargs: dict[str, Any] = {
                "headers": request_headers,
                "params": params,
                "json": json_body,
                "timeout": client_timeout,
            }
            if self._ssl_context is not None and self._external_session is not None:
                request_kwargs["ssl"] = self._ssl_context

            try:
                async with session.request(method, self._build_url(path), **request_kwargs) as resp:
                    body_text = await resp.text(errors="replace")
                    if not 200 <= resp.status < 300:
                        self._breaker.record_failure()
                        settled = True
                        raw_body = body_text.strip()
                        redacted_body = self._redact(raw_body) if raw_body else ""
                        snippet = redacted_body[:400] or "(空响应)"
                        raise ApiOpsClientError(f"{self._name} HTTP {resp.status}: {snippet}")
            except CircuitOpenError:
                raise
            except (asyncio.TimeoutError, TimeoutError) as exc:
                self._breaker.record_failure()
                settled = True
                raise ApiOpsClientError(
                    f"{self._name} 请求超时（{effective_timeout:g}s），未自动重试"
                ) from exc
            except aiohttp.ClientError as exc:
                self._breaker.record_failure()
                settled = True
                raise ApiOpsClientError(f"{self._name} 网络请求失败: {self._redact(str(exc))}") from exc

            try:
                parsed = json.loads(body_text) if body_text.strip() else {}
            except (ValueError, TypeError) as exc:
                self._breaker.record_failure()
                settled = True
                raise ApiOpsClientError(f"{self._name} 返回了无效 JSON") from exc

            if isinstance(parsed, list):
                parsed = {"items": parsed}
            elif not isinstance(parsed, dict):
                self._breaker.record_failure()
                settled = True
                raise ApiOpsClientError(f"{self._name} JSON 响应格式异常")

            if parsed.get("success") is False or parsed.get("ok") is False:
                self._breaker.record_failure()
                settled = True
                message = self._redact(str(parsed.get("message") or parsed.get("error") or "业务请求被拒绝"))[:400]
                raise ApiOpsClientError(f"{self._name} 业务请求失败: {message}")

            self._breaker.record_success()
            settled = True
            return parsed
        finally:
            if not settled:
                self._breaker.release_half_open()


class Sub2ApiClient(_BaseAsyncClient):
    """Sub2API async HTTPS client enforcing strict read_key vs write_key separation."""

    def __init__(
        self,
        *,
        base_url: str,
        read_key: str,
        write_key: str = "",
        read_timeout: float = DEFAULT_READ_TIMEOUT,
        health_timeout: float = DEFAULT_HEALTH_TIMEOUT,
        circuit_breaker: CircuitBreaker | None = None,
        ssl_context: ssl.SSLContext | None = None,
        session: aiohttp.ClientSession | None = None,
        allow_insecure_http_for_tests: bool = False,
    ) -> None:
        self._read_key = str(read_key or "").strip()
        self._write_key = str(write_key or "").strip()
        if not self._read_key:
            raise ClientAuthError("Sub2API 缺少 read_key")
        super().__init__(
            name="Sub2API",
            base_url=base_url,
            read_timeout=read_timeout,
            health_timeout=health_timeout,
            circuit_breaker=circuit_breaker,
            ssl_context=ssl_context,
            session=session,
            extra_secrets=(self._read_key, self._write_key),
            allow_insecure_http_for_tests=allow_insecure_http_for_tests,
        )

    @classmethod
    def from_credentials(
        cls,
        creds: Sub2ApiCredentials,
        **kwargs: Any,
    ) -> Sub2ApiClient:
        return cls(
            base_url=creds.base_url,
            read_key=creds.read_key,
            write_key=creds.write_key,
            **kwargs,
        )

    def _read_headers(self) -> dict[str, str]:
        return {"x-api-key": self._read_key}

    def _write_headers(self, *, idempotency_key: str | None = None) -> dict[str, str]:
        # Strict code-level separation: NEVER fall back to read_key on mutations.
        if not self._write_key:
            raise ClientAuthError("Sub2API 写操作需要独立的 write_key，拒绝回退使用 read_key")
        headers = {"x-api-key": self._write_key}
        if idempotency_key:
            headers["Idempotency-Key"] = str(idempotency_key).strip()
        return headers

    # --- Tier 1 (Read-Only / Health) ---

    async def health_check(self) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/health",
            headers=self._read_headers(),
            timeout=self._health_timeout,
        )

    @staticmethod
    def _extract_model_names(raw_items: Any) -> list[str]:
        models: list[str] = []

        def _add(val: Any) -> None:
            text = str(val or "").strip()
            if text and text not in models:
                models.append(text)

        def _walk_items(items: Any) -> None:
            if not isinstance(items, list):
                return
            for entry in items:
                if isinstance(entry, str):
                    _add(entry)
                elif isinstance(entry, dict):
                    has_group_fields = any(
                        k in entry
                        for k in (
                            "model_routing",
                            "model_allowlist",
                            "supported_models",
                            "models",
                            "default_mapped_model",
                            "supported_model_scopes",
                            "model_pricing",
                            "rate_multiplier",
                            "platform",
                        )
                    )
                    if has_group_fields:
                        status_val = entry.get("status")
                        if isinstance(status_val, str) and status_val.strip().lower() not in {"", "active", "enabled"}:
                            continue
                        routing = entry.get("model_routing")
                        if isinstance(routing, dict):
                            for k in routing.keys():
                                _add(k)
                        allowlist = entry.get("model_allowlist")
                        if isinstance(allowlist, dict):
                            nested_models = allowlist.get("models")
                            if isinstance(nested_models, list):
                                _walk_items(nested_models)
                            else:
                                for k, v in allowlist.items():
                                    if k not in {"enabled", "models"} and v:
                                        _add(k)
                        elif isinstance(allowlist, list):
                            _walk_items(allowlist)
                        for list_key in ("models", "supported_models"):
                            if entry.get(list_key) is not None:
                                _walk_items(entry.get(list_key))
                        pricing = entry.get("model_pricing")
                        if isinstance(pricing, list):
                            for p_entry in pricing:
                                if isinstance(p_entry, dict):
                                    m_name = p_entry.get("model") or p_entry.get("id")
                                    if isinstance(m_name, str):
                                        _add(m_name)
                        mapped = entry.get("default_mapped_model")
                        if isinstance(mapped, str) and mapped.strip():
                            _add(mapped)
                    else:
                        val = entry.get("id") or entry.get("name") or ""
                        if isinstance(val, str):
                            _add(val)

        if isinstance(raw_items, dict):
            nested = raw_items.get("groups") or raw_items.get("items") or raw_items.get("models")
            if isinstance(nested, list):
                _walk_items(nested)
        elif isinstance(raw_items, list):
            _walk_items(raw_items)
        return models

    async def list_models(self) -> list[str]:
        payload = await self._request_json(
            "GET",
            "/api/v1/admin/groups/all",
            headers=self._read_headers(),
            timeout=self._read_timeout,
        )
        raw_items = payload.get("data")
        if raw_items is None:
            raw_items = payload.get("models")
        if raw_items is None:
            raw_items = payload.get("items", [])
        return self._extract_model_names(raw_items)

    async def list_accounts(self, *, page: int = 1, page_size: int = 50) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/v1/admin/accounts",
            headers=self._read_headers(),
            params={"page": int(page), "page_size": int(page_size)},
            timeout=self._read_timeout,
        )

    async def get_model_plaza(self) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/v1/model-plaza",
            headers=self._read_headers(),
            timeout=self._read_timeout,
        )

    async def get_groups_all(self) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/v1/admin/groups/all",
            headers=self._read_headers(),
            timeout=self._read_timeout,
        )

    async def get_dashboard_stats(self) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/v1/admin/dashboard/stats",
            headers=self._read_headers(),
            timeout=self._read_timeout,
        )

    async def get_ops_overview(self) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/v1/admin/ops/dashboard/overview",
            headers=self._read_headers(),
            timeout=self._read_timeout,
        )

    async def get_ops_latency(self) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/v1/admin/ops/dashboard/latency-histogram",
            headers=self._read_headers(),
            timeout=self._read_timeout,
        )

    async def get_users_ranking(
        self,
        *,
        start_date: str,
        end_date: str,
        limit: int = 10,
        timezone_name: str = "Asia/Shanghai",
    ) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/v1/admin/dashboard/users-ranking",
            headers=self._read_headers(),
            params={
                "start_date": str(start_date),
                "end_date": str(end_date),
                "limit": max(1, min(int(limit), 50)),
                "timezone": str(timezone_name or "Asia/Shanghai"),
            },
            timeout=self._read_timeout,
        )

    async def list_users(
        self,
        *,
        search: str = "",
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": max(1, int(page)), "page_size": max(1, min(int(page_size), 100))}
        if str(search or "").strip():
            params["search"] = str(search).strip()
        return await self._request_json(
            "GET",
            "/api/v1/admin/users",
            headers=self._read_headers(),
            params=params,
            timeout=self._read_timeout,
        )

    async def find_user_by_email(self, email: str) -> dict[str, Any] | None:
        target = str(email or "").strip().lower()
        if not target:
            return None
        payload = await self.list_users(search=target, page=1, page_size=20)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return None
        for user in items:
            if not isinstance(user, dict):
                continue
            u_email = str(user.get("email") or "").strip().lower()
            if u_email == target:
                return user
        return None

    async def find_user_by_username(self, username: str) -> dict[str, Any] | None:
        target = str(username or "").strip()
        if not target:
            return None
        payload = await self.list_users(search=target, page=1, page_size=100)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return None
        if len(items) >= 100:
            raise ApiOpsClientError("Sub2API 用户名搜索结果达到 100 条，无法证明唯一命中")
        matches = [
            user
            for user in items
            if isinstance(user, dict) and str(user.get("username") or "").strip() == target
        ]
        if len(matches) > 1:
            raise ApiOpsClientError("Sub2API 用户名存在多个精确匹配，拒绝返回非唯一用户")
        return matches[0] if matches else None

    async def find_recharge_user(self, identity: str) -> dict[str, Any] | None:
        target = str(identity or "").strip()
        if not target:
            return None
        payload = await self.list_users(search=target, page=1, page_size=100)
        return _resolve_recharge_user(payload, target, site_name="Sub2API")

    async def get_user_by_id(self, user_id: str | int) -> dict[str, Any]:
        safe_id = _validate_segment(user_id, label="user_id")
        return await self._request_json(
            "GET",
            f"/api/v1/admin/users/{safe_id}",
            headers=self._read_headers(),
            timeout=self._read_timeout,
        )

    async def get_user_usage(self, user_id: str | int, *, period: str = "today") -> dict[str, Any]:
        safe_id = _validate_segment(user_id, label="user_id")
        return await self._request_json(
            "GET",
            f"/api/v1/admin/users/{safe_id}/usage",
            headers=self._read_headers(),
            params={"period": str(period or "today").strip()},
            timeout=self._read_timeout,
        )

    async def get_user_balance_history(
        self,
        user_id: str | int,
        *,
        page: int = 1,
        page_size: int = 20,
    ) -> dict[str, Any]:
        safe_id = _validate_segment(user_id, label="user_id")
        return await self._request_json(
            "GET",
            f"/api/v1/admin/users/{safe_id}/balance-history",
            headers=self._read_headers(),
            params={"page": max(1, int(page)), "page_size": max(1, min(int(page_size), 50))},
            timeout=self._read_timeout,
        )

    async def list_promo_codes(self, *, page: int = 1, page_size: int = 20) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/v1/admin/promo-codes",
            headers=self._read_headers(),
            params={"page": max(1, int(page)), "page_size": max(1, min(int(page_size), 50))},
            timeout=self._read_timeout,
        )

    async def get_dashboard_models(
        self,
        *,
        start_date: str,
        end_date: str,
        timezone_name: str = "Asia/Shanghai",
    ) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/v1/admin/dashboard/models",
            headers=self._read_headers(),
            params={
                "start_date": str(start_date),
                "end_date": str(end_date),
                "timezone": str(timezone_name or "Asia/Shanghai"),
            },
            timeout=self._read_timeout,
        )

    async def get_dashboard_groups(
        self,
        *,
        start_date: str,
        end_date: str,
        timezone_name: str = "Asia/Shanghai",
    ) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/v1/admin/dashboard/groups",
            headers=self._read_headers(),
            params={
                "start_date": str(start_date),
                "end_date": str(end_date),
                "timezone": str(timezone_name or "Asia/Shanghai"),
            },
            timeout=self._read_timeout,
        )

    async def get_ops_account_availability(self) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/v1/admin/ops/account-availability",
            headers=self._read_headers(),
            timeout=self._read_timeout,
        )

    async def get_user_subscriptions(self, user_id: str | int) -> dict[str, Any]:
        safe_id = _validate_segment(user_id, label="user_id")
        return await self._request_json(
            "GET",
            f"/api/v1/admin/users/{safe_id}/subscriptions",
            headers=self._read_headers(),
            timeout=self._read_timeout,
        )

    async def get_user_platform_quotas(self, user_id: str | int) -> dict[str, Any]:
        safe_id = _validate_segment(user_id, label="user_id")
        return await self._request_json(
            "GET",
            f"/api/v1/admin/users/{safe_id}/platform-quotas",
            headers=self._read_headers(),
            timeout=self._read_timeout,
        )

    async def list_announcements(self, *, page: int = 1, page_size: int = 5) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/v1/admin/announcements",
            headers=self._read_headers(),
            params={"page": max(1, int(page)), "page_size": max(1, min(int(page_size), 20))},
            timeout=self._read_timeout,
        )

    async def get_public_settings(self) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/v1/settings/public",
            headers=self._read_headers(),
            timeout=self._read_timeout,
        )

    async def get_status(self) -> dict[str, Any]:
        health = await self.health_check()
        ok = health.get("ok") is not False and health.get("success") is not False
        status_val = health.get("status")
        if isinstance(status_val, str) and status_val.strip().lower() not in {"ok", "healthy", "up"}:
            ok = False
        return {"ok": bool(ok), "health": health}

    # --- Tier 2 (State-Changing Writes — require confirmation & write_key) ---

    async def set_account_enabled(
        self,
        account_id: str,
        enabled: bool,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        safe_id = _validate_segment(account_id, label="account_id")
        return await self._request_json(
            "PUT",
            f"/api/v1/admin/accounts/{safe_id}",
            headers=self._write_headers(idempotency_key=idempotency_key),
            json_body={"status": "active" if enabled else "disabled"},
            timeout=self._read_timeout,
        )

    async def update_account(
        self,
        account_id: str,
        *,
        concurrency: int | None = None,
        weight: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        safe_id = _validate_segment(account_id, label="account_id")
        body: dict[str, Any] = {}
        if concurrency is not None:
            if int(concurrency) < 0:
                raise ValueError("concurrency 不能为负数")
            body["concurrency"] = int(concurrency)
        if weight is not None:
            if int(weight) < 0:
                raise ValueError("weight 不能为负数")
            body["weight"] = int(weight)
        if not body:
            raise ValueError("至少需要提供 concurrency 或 weight")
        return await self._request_json(
            "PUT",
            f"/api/v1/admin/accounts/{safe_id}",
            headers=self._write_headers(idempotency_key=idempotency_key),
            json_body=body,
            timeout=self._read_timeout,
        )

    async def redeem_code(
        self,
        code: str,
        *,
        idempotency_key: str,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        redeem_val = str(code or "").strip()
        idem_val = str(idempotency_key or "").strip()
        if not redeem_val:
            raise ValueError("兑换码不能为空")
        if not idem_val:
            raise ValueError("redeem_code 必须提供 Idempotency-Key")
        body: dict[str, Any] = {"code": redeem_val}
        if account_id is not None and str(account_id).strip():
            body["account_id"] = _validate_segment(account_id, label="account_id")
        return await self._request_json(
            "POST",
            "/api/v1/admin/redeem-codes/create-and-redeem",
            headers=self._write_headers(idempotency_key=idem_val),
            json_body=body,
            timeout=self._read_timeout,
        )

    async def credit_user_balance(
        self,
        user_id: str | int,
        amount_usd: float,
        *,
        notes: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        return await self.adjust_user_balance(
            user_id,
            amount_usd,
            operation="add",
            notes=notes,
            idempotency_key=idempotency_key,
        )

    async def adjust_user_balance(
        self,
        user_id: str | int,
        amount_usd: float,
        *,
        operation: str,
        notes: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        safe_id = _validate_segment(user_id, label="user_id")
        op = str(operation or "").strip().lower()
        if op not in {"add", "subtract"}:
            raise ValueError("operation 仅支持 add 或 subtract")
        amount = round(float(amount_usd), 6)
        if amount <= 0:
            raise ValueError("adjust amount_usd 必须大于 0")
        idem_val = str(idempotency_key or "").strip()
        if not idem_val:
            raise ValueError("adjust_user_balance 必须提供 Idempotency-Key")
        payload = await self._request_json(
            "POST",
            f"/api/v1/admin/users/{safe_id}/balance",
            headers=self._write_headers(idempotency_key=idem_val),
            json_body={
                "balance": amount,
                "operation": op,
                "notes": str(notes or "").strip()[:200],
            },
            timeout=self._read_timeout,
        )
        confirmed = (
            type(payload["code"]) is int and payload["code"] == 0
            if "code" in payload else payload.get("ok") is True or payload.get("success") is True
        )
        if not confirmed:
            raise ApiOpsClientError("Sub2API 调额接口未明确返回成功；结果待核对，禁止重试")
        return payload


class NewApiClient(_BaseAsyncClient):
    """New API async HTTPS client using Authorization Bearer + New-Api-User."""

    def __init__(
        self,
        *,
        base_url: str,
        admin_token: str,
        user_id: str,
        read_timeout: float = DEFAULT_READ_TIMEOUT,
        health_timeout: float = DEFAULT_HEALTH_TIMEOUT,
        circuit_breaker: CircuitBreaker | None = None,
        ssl_context: ssl.SSLContext | None = None,
        session: aiohttp.ClientSession | None = None,
        allow_insecure_http_for_tests: bool = False,
    ) -> None:
        self._admin_token = str(admin_token or "").strip()
        self._user_id = str(user_id or "").strip()
        self._cached_quota_per_unit: int | None = None
        if not self._admin_token:
            raise ClientAuthError("New API 缺少 admin_token")
        if not self._user_id:
            raise ClientAuthError("New API 缺少 user_id")
        super().__init__(
            name="NewAPI",
            base_url=base_url,
            read_timeout=read_timeout,
            health_timeout=health_timeout,
            circuit_breaker=circuit_breaker,
            ssl_context=ssl_context,
            session=session,
            extra_secrets=(self._admin_token,),
            allow_insecure_http_for_tests=allow_insecure_http_for_tests,
        )

    @classmethod
    def from_credentials(
        cls,
        creds: NewApiCredentials,
        **kwargs: Any,
    ) -> NewApiClient:
        return cls(
            base_url=creds.base_url,
            admin_token=creds.admin_token,
            user_id=creds.user_id,
            **kwargs,
        )

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._admin_token}",
            "New-Api-User": self._user_id,
        }

    # --- Tier 1 (Read-Only / Single-Target Health & Error Clear) ---

    async def health_check(self) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/status",
            headers=self._auth_headers(),
            timeout=self._health_timeout,
        )

    async def list_models(self) -> list[str]:
        payload = await self._request_json(
            "GET",
            "/api/models",
            headers=self._auth_headers(),
            timeout=self._read_timeout,
        )
        raw_items = payload.get("data")
        if raw_items is None:
            raw_items = payload.get("models")
        if raw_items is None:
            raw_items = payload.get("items", [])
        models: list[str] = []
        if isinstance(raw_items, dict):
            # New API /api/models sometimes returns {group: [model, ...]} or {model: ...}
            for key, val in raw_items.items():
                if isinstance(val, list):
                    for item in val:
                        text = str(item or "").strip()
                        if text and text not in models:
                            models.append(text)
                else:
                    text = str(key or "").strip()
                    if text and text not in models:
                        models.append(text)
        elif isinstance(raw_items, list):
            for entry in raw_items:
                if isinstance(entry, str):
                    text = entry.strip()
                elif isinstance(entry, dict):
                    text = str(entry.get("id") or entry.get("name") or "").strip()
                else:
                    text = ""
                if text and text not in models:
                    models.append(text)
        return models

    async def list_channels(self, *, page: int = 0, page_size: int = 50) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/channel/",
            headers=self._auth_headers(),
            params={"p": int(page), "page_size": int(page_size)},
            timeout=self._read_timeout,
        )

    async def test_channel(self, channel_id: str | int) -> dict[str, Any]:
        safe_id = _validate_segment(channel_id, label="channel_id")
        return await self._request_json(
            "GET",
            f"/api/channel/test/{safe_id}",
            headers=self._auth_headers(),
            timeout=self._health_timeout,
        )

    async def clear_channel_error(self, channel_id: str | int) -> dict[str, Any]:
        coerced_id = self._coerce_id(channel_id, label="channel_id")
        return await self._request_json(
            "POST",
            f"/api/channel/{coerced_id}/status",
            headers=self._auth_headers(),
            json_body={"status": 1},
            timeout=self._read_timeout,
        )

    async def list_tokens(self, *, page: int = 0, page_size: int = 50) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/token/",
            headers=self._auth_headers(),
            params={"p": int(page), "size": int(page_size)},
            timeout=self._read_timeout,
        )

    async def get_pricing(self) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/pricing",
            headers=self._auth_headers(),
            timeout=self._read_timeout,
        )

    async def get_rankings_users(
        self,
        *,
        period: str = "today",
        sort: str = "tokens",
        limit: int = 10,
    ) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/rankings/users",
            headers=self._auth_headers(),
            params={
                "period": str(period or "today"),
                "sort": str(sort or "tokens"),
                "limit": max(3, min(int(limit), 50)),
            },
            timeout=self._read_timeout,
        )

    async def get_rankings_models(
        self,
        *,
        period: str = "today",
        limit: int = 10,
    ) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/rankings/users",
            headers=self._auth_headers(),
            params={
                "view": "models",
                "period": str(period or "today"),
                "limit": max(3, min(int(limit), 50)),
            },
            timeout=self._read_timeout,
        )

    async def get_notice(self) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/notice",
            headers=self._auth_headers(),
            timeout=self._read_timeout,
        )

    async def get_raw_models(self) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/models",
            headers=self._auth_headers(),
            timeout=self._read_timeout,
        )

    async def get_global_log_stat(
        self,
        *,
        start_timestamp: int,
        end_timestamp: int,
        log_type: int = 2,
    ) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/log/stat",
            headers=self._auth_headers(),
            params={
                "start_timestamp": int(start_timestamp),
                "end_timestamp": int(end_timestamp),
                "log_type": int(log_type),
            },
            timeout=self._read_timeout,
        )

    async def get_quota_per_unit(self) -> int:
        if self._cached_quota_per_unit is not None and self._cached_quota_per_unit > 0:
            return self._cached_quota_per_unit
        try:
            payload = await self.health_check()
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            raw = int(data.get("quota_per_unit") or 500_000)
            if raw > 0:
                self._cached_quota_per_unit = raw
                return raw
        except Exception:
            pass
        return 500_000

    async def get_recharge_quota_per_unit(self) -> int:
        payload = await self.health_check()
        data = payload.get("data")
        quota_per_unit = data.get("quota_per_unit") if isinstance(data, dict) else None
        if isinstance(quota_per_unit, bool) or not isinstance(quota_per_unit, int) or quota_per_unit <= 0:
            raise ApiOpsClientError("NewAPI 健康检查 data.quota_per_unit 必须为正整数")
        return quota_per_unit

    async def search_users(self, keyword: str, *, page: int = 0, page_size: int = 20) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/user/search",
            headers=self._auth_headers(),
            params={"keyword": str(keyword or "").strip(), "p": int(page), "page_size": int(page_size)},
            timeout=self._read_timeout,
        )

    async def find_user_by_email(self, email: str) -> dict[str, Any] | None:
        target = str(email or "").strip().lower()
        if not target:
            return None
        payload = await self.search_users(target, page=0, page_size=20)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return None
        for user in items:
            if not isinstance(user, dict):
                continue
            u_email = str(user.get("email") or "").strip().lower()
            u_name = str(user.get("username") or "").strip().lower()
            if u_email == target or u_name == target:
                return user
        return None

    async def find_user_by_username(self, username: str) -> dict[str, Any] | None:
        target = str(username or "").strip()
        if not target:
            return None
        payload = await self.search_users(target, page=0, page_size=100)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return None
        if len(items) >= 100:
            raise ApiOpsClientError("NewAPI 用户名搜索结果达到 100 条，无法证明唯一命中")
        matches = [
            user
            for user in items
            if isinstance(user, dict) and str(user.get("username") or "").strip() == target
        ]
        if len(matches) > 1:
            raise ApiOpsClientError("NewAPI 用户名存在多个精确匹配，拒绝返回非唯一用户")
        return matches[0] if matches else None

    async def find_recharge_user(self, identity: str) -> dict[str, Any] | None:
        target = str(identity or "").strip()
        if not target:
            return None
        payload = await self.search_users(target, page=0, page_size=100)
        return _resolve_recharge_user(payload, target, site_name="NewAPI")

    async def get_user_by_id(self, user_id: str | int) -> dict[str, Any]:
        safe_id = _validate_segment(user_id, label="user_id")
        return await self._request_json(
            "GET",
            f"/api/user/{safe_id}",
            headers=self._auth_headers(),
            timeout=self._read_timeout,
        )

    async def get_user_log_stat(
        self,
        *,
        username: str,
        start_timestamp: int,
        end_timestamp: int,
        log_type: int = 2,
    ) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/log/stat",
            headers=self._auth_headers(),
            params={
                "username": str(username or "").strip(),
                "start_timestamp": int(start_timestamp),
                "end_timestamp": int(end_timestamp),
                "log_type": int(log_type),
            },
            timeout=self._read_timeout,
        )

    async def get_user_logs(
        self,
        *,
        username: str,
        start_timestamp: int,
        end_timestamp: int,
        page: int = 0,
        page_size: int = 50,
        log_type: int = 2,
    ) -> dict[str, Any]:
        return await self._request_json(
            "GET",
            "/api/log/",
            headers=self._auth_headers(),
            params={
                "p": int(page),
                "page_size": max(1, min(int(page_size), 100)),
                "username": str(username or "").strip(),
                "start_timestamp": int(start_timestamp),
                "end_timestamp": int(end_timestamp),
                "type": int(log_type),
            },
            timeout=self._read_timeout,
        )

    async def create_redemption_code(
        self,
        *,
        name: str,
        quota: int,
        count: int = 1,
        expired_time: int = 0,
    ) -> dict[str, Any]:
        clean_name = str(name or "").strip()[:100]
        if not clean_name:
            raise ValueError("兑换码名称不能为空")
        if int(quota) <= 0:
            raise ValueError("quota 必须大于 0")
        return await self._request_json(
            "POST",
            "/api/redemption/",
            headers=self._auth_headers(),
            json_body={
                "name": clean_name,
                "quota": int(quota),
                "count": max(1, min(int(count), 10)),
                "expired_time": max(0, int(expired_time)),
            },
            timeout=self._read_timeout,
        )

    # --- Tier 2 (State-Changing Writes — require confirmation) ---

    @staticmethod
    def _coerce_id(raw_id: str | int, *, label: str) -> int | str:
        safe_id = _validate_segment(raw_id, label=label)
        return int(safe_id) if safe_id.isdigit() else safe_id

    async def credit_user_quota(self, user_id: str | int, quota: int) -> dict[str, Any]:
        if isinstance(quota, bool) or not isinstance(quota, int) or quota <= 0:
            raise ValueError("quota 必须为正整数")
        coerced_id = self._coerce_id(user_id, label="user_id")
        payload = await self._request_json(
            "POST",
            "/api/user/manage",
            headers=self._auth_headers(),
            json_body={
                "id": coerced_id,
                "action": "add_quota",
                "mode": "add",
                "value": quota,
            },
            timeout=self._read_timeout,
        )
        if payload.get("success") is not True:
            raise ApiOpsClientError("NewAPI 加额接口未明确返回 success=true；结果待核对，禁止重试")
        return payload

    async def set_channel_enabled(self, channel_id: str | int, enabled: bool) -> dict[str, Any]:
        coerced_id = self._coerce_id(channel_id, label="channel_id")
        return await self._request_json(
            "POST",
            f"/api/channel/{coerced_id}/status",
            headers=self._auth_headers(),
            json_body={"status": 1 if enabled else 2},
            timeout=self._read_timeout,
        )

    async def update_channel(
        self,
        channel_id: str | int,
        *,
        weight: int | None = None,
        priority: int | None = None,
        quota: int | None = None,
    ) -> dict[str, Any]:
        coerced_id = self._coerce_id(channel_id, label="channel_id")
        body: dict[str, Any] = {"id": coerced_id}
        if weight is not None:
            if int(weight) < 0:
                raise ValueError("weight 不能为负数")
            body["weight"] = int(weight)
        if priority is not None:
            body["priority"] = int(priority)
        if quota is not None:
            if int(quota) < 0:
                raise ValueError("quota 不能为负数")
            body["quota"] = int(quota)
        if len(body) == 1:
            raise ValueError("至少需要提供 weight、priority 或 quota")
        return await self._request_json(
            "PUT",
            "/api/channel/",
            headers=self._auth_headers(),
            json_body=body,
            timeout=self._read_timeout,
        )

    async def create_token(
        self,
        *,
        name: str,
        remain_quota: int = 0,
        unlimited_quota: bool = False,
        models: str = "",
    ) -> dict[str, Any]:
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("令牌名称不能为空")
        if int(remain_quota) < 0:
            raise ValueError("remain_quota 不能为负数")
        return await self._request_json(
            "POST",
            "/api/token/",
            headers=self._auth_headers(),
            json_body={
                "name": clean_name,
                "remain_quota": int(remain_quota),
                "unlimited_quota": bool(unlimited_quota),
                "models": str(models or "").strip(),
            },
            timeout=self._read_timeout,
        )

    async def set_token_enabled(self, token_id: str | int, enabled: bool) -> dict[str, Any]:
        coerced_id = self._coerce_id(token_id, label="token_id")
        return await self._request_json(
            "PUT",
            "/api/token/",
            headers=self._auth_headers(),
            json_body={"id": coerced_id, "status": 1 if enabled else 2},
            timeout=self._read_timeout,
        )
