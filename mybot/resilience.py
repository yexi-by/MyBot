"""上游错误分类、按精确路由冷却退避与可选 asyncio.Event 并发限制。"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Literal
from urllib.parse import urlsplit

from .contracts import JsonObject, JsonValue
from .diagnostics import remote_error_metadata
from .settings import DEFAULT_QUOTA_COOLDOWN_SECONDS, ModelEndpoint, ProviderSettings

RequestKind = Literal["model", "subagent", "compaction"]
ErrorClass = Literal["transient", "rate_limit_short", "quota_exhausted", "context_overflow", "permanent"]
RouteKey = tuple[str, str, str, str]

COMPACTION_MAX_RETRIES = 2
SHORT_RATE_LIMIT_MAX_SECONDS = 120.0
RATE_LIMIT_COOLDOWN_CAP_SECONDS = 60.0
QUOTA_DEFAULT_OPEN_SECONDS = float(DEFAULT_QUOTA_COOLDOWN_SECONDS)
TRANSIENT_BREAKER_THRESHOLD = 5
TRANSIENT_BREAKER_SECONDS = 30.0

_PERMANENT_CODES = frozenset({
    "invalid_request_error", "invalid_request", "invalid_argument", "invalid_value",
    "authentication_error", "unauthenticated", "permission_error", "permission_denied",
    "model_not_found", "unsupported_parameter",
})
_CONTENT_POLICY_CODES = frozenset({
    "prohibited_content",
    "content_filter",
    "content_policy_violation",
    "policy_violation",
    "safety_blocked",
    "datainspectionfailed",
    "data_inspection_failed",
})
_CONTENT_POLICY_PHRASES = (
    "prohibited_content",
    "ended generation for content policy",
    "blocked by gemini's filters",
    "content_policy_violation",
    "output blocked by content filtering policy",
)
_QUOTA_CODES = frozenset({
    "insufficient_quota", "quota_exceeded", "daily_limit_exceeded", "billing_hard_limit_reached",
})
_RATE_LIMIT_CODES = frozenset({
    "rate_limit_exceeded", "rate_limited", "too_many_requests", "resource_exhausted",
})
_OVERFLOW_CODES = frozenset({
    "context_length_exceeded", "context_window_exceeded", "max_context_length_exceeded",
})
_OVERFLOW_PHRASES = (
    "maximum context length", "exceeds the context window", "context window exceeded",
    "input tokens exceed", "prompt is too long",
)
_INVALID_MEDIA_CODES = frozenset({
    "invalid_media", "unsupported_media_type",
    "invalid_image", "invalid_image_format", "invalid_image_url",
    "invalid_audio", "unsupported_file",
})
_INVALID_MEDIA_PHRASES = (
    "file or media data is empty",
    "media data is empty, corrupted, or malformed",
    "unable to process input image",
    "could not process image",
    "unsupported image",
    "corrupted image",
    "invalid audio",
    "audio data is empty",
)


def sanitize_endpoint_url(url: str) -> str:
    """剥离 URL 中的 userinfo、查询参数与片段，并统一裸域名 /v1 规范。"""
    stripped = url.strip().rstrip("/")
    if not stripped:
        return ""
    parsed = urlsplit(stripped)
    if not parsed.scheme or not parsed.netloc:
        return stripped.split("?", 1)[0].split("#", 1)[0]
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    return f"{parsed.scheme}://{netloc}{parsed.path.rstrip('/') or '/v1'}"


class ProviderError(RuntimeError):
    """可直接显示的、已脱敏的模型错误。"""


class ContextLimitError(ProviderError): ...
class CompactionError(ProviderError): ...
class ContextWindowExceeded(ProviderError): ...


class ModelRequestError(ProviderError):
    def __init__(
        self, message: str, *, reason: str, error_class: ErrorClass = "transient",
        retryable: bool = False, http_status: int = 0,
        retry_after: float | None = None, reset_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.error_class: ErrorClass = error_class
        self.retryable = retryable
        self.http_status = http_status
        self.retry_after = retry_after
        self.reset_seconds = reset_seconds


class QuotaExhaustedError(ModelRequestError):
    def __init__(
        self, message: str, *, reason: str = "quota_exhausted",
        http_status: int = 429, reset_seconds: float | None = None,
    ) -> None:
        super().__init__(
            message, reason=reason, error_class="quota_exhausted",
            retryable=False, http_status=http_status, reset_seconds=reset_seconds,
        )


class CircuitOpenError(ModelRequestError):
    def __init__(
        self, message: str, *, reason: str = "cooldown",
        error_class: ErrorClass = "quota_exhausted", remaining_seconds: float = 0.0,
    ) -> None:
        super().__init__(
            message, reason=reason, error_class=error_class,
            retryable=False, reset_seconds=remaining_seconds,
        )
        self.remaining_seconds = remaining_seconds


@dataclass(frozen=True)
class ClassifiedError:
    error_class: ErrorClass
    message: str
    reason: str
    retryable: bool
    http_status: int
    retry_after: float | None = None
    reset_seconds: float | None = None


def parse_retry_after_raw(value: str | None) -> float | None:
    if not value or not (stripped := value.strip()):
        return None
    try:
        seconds = float(stripped)
    except ValueError:
        try:
            dt = parsedate_to_datetime(stripped)
            seconds = (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp() - time.time()
        except TypeError, ValueError, OverflowError:
            return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


def retry_after_seconds(value: str | None) -> float | None:
    raw = parse_retry_after_raw(value)
    return min(RATE_LIMIT_COOLDOWN_CAP_SECONDS, raw) if raw is not None and raw > 0.0 else None


def retry_delay(retry: int, retry_after: float | None) -> float:
    if retry_after is not None and math.isfinite(retry_after) and retry_after > 0.0:
        return retry_after
    return min(30.0, 2.0 ** min(retry - 1, 5))


def _extract_error_fields(payload: JsonValue | None) -> tuple[JsonObject, set[str], str]:
    raw = payload[0] if isinstance(payload, list) and payload else payload
    data: JsonObject = raw if isinstance(raw, dict) else {}
    err = data.get("error")
    err_dict: JsonObject = err if isinstance(err, dict) else data
    msg = err if isinstance(err, str) else err_dict.get("message")
    codes = {
        val.strip()[:128].lower()
        for src in (err_dict, data)
        for key in ("code", "type", "status")
        if isinstance(val := src.get(key), str) and val.strip()
    } - {"failed", "error"}
    norm: JsonObject = data if isinstance(err, (dict, str)) else {"error": err_dict}
    return norm, codes, msg if isinstance(msg, str) else ""


def is_context_overflow(data: JsonValue) -> bool:
    _, codes, msg = _extract_error_fields(data)
    return bool(codes & _OVERFLOW_CODES) or any(p in msg[:4096].lower() for p in _OVERFLOW_PHRASES)


def _extract_error_detail_reasons(norm_data: JsonObject) -> set[str]:
    err = norm_data.get("error")
    err_dict = err if isinstance(err, dict) else norm_data
    details = err_dict.get("details")
    if not isinstance(details, list):
        return set()
    return {
        reason.strip()[:128].lower()
        for item in details
        if isinstance(item, dict)
        and isinstance(reason := item.get("reason"), str)
        and reason.strip()
    }


def is_invalid_media(data: JsonValue) -> bool:
    norm_data, codes, msg = _extract_error_fields(data)
    all_codes = codes | _extract_error_detail_reasons(norm_data)
    return bool(all_codes & _INVALID_MEDIA_CODES) or any(
        p in msg[:4096].lower() for p in _INVALID_MEDIA_PHRASES
    )


def is_content_policy_rejected(data: JsonValue) -> bool:
    """识别上游明确的内容策略拦截（含流式/网关包装为 upstream_error 或 502 的情形）。"""
    norm_data, codes, msg = _extract_error_fields(data)
    all_codes = codes | _extract_error_detail_reasons(norm_data)
    return bool(all_codes & _CONTENT_POLICY_CODES) or any(
        p in msg[:4096].lower() for p in _CONTENT_POLICY_PHRASES
    )


def permanent_request_error(data: JsonValue) -> bool:
    return (
        bool(_extract_error_fields(data)[1] & (_PERMANENT_CODES | _QUOTA_CODES))
        or is_content_policy_rejected(data)
    )


def _format_duration_cn(seconds: float) -> str:
    hours, rem = divmod(max(1, int(round(seconds))), 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours} 小时 {minutes} 分钟" if minutes else f"{hours} 小时"
    return f"{minutes} 分钟" if minutes else f"{secs} 秒"


def classify_provider_error(
    http_status: int,
    headers: Mapping[str, str] | None = None,
    payload: JsonValue | None = None,
    *,
    quota_default_open_seconds: float = QUOTA_DEFAULT_OPEN_SECONDS,
) -> ClassifiedError:
    """按 HTTP 状态码、结构化错误码与 Retry-After 分类错误，保留脱敏后的 error.message 摘要。"""
    norm_data, codes, _ = _extract_error_fields(payload)
    suffix = f"；{details}" if (details := remote_error_metadata(norm_data)) else ""
    raw = payload[0] if isinstance(payload, list) and payload else payload
    raw_dict: JsonObject = raw if isinstance(raw, dict) else {}
    if (
        http_status in (400, 422)
        or (http_status == 200 and (raw_dict.get("status") == "failed" or bool(raw_dict.get("error"))))
    ) and is_context_overflow(payload):
        return ClassifiedError("context_overflow", f"模型接口报告输入上下文超过窗口{suffix}", "context_overflow", False, http_status)

    retry_hdr = next((v for k, v in (headers or {}).items() if k.lower() == "retry-after"), None)
    raw_retry = parse_retry_after_raw(retry_hdr)
    capped = min(RATE_LIMIT_COOLDOWN_CAP_SECONDS, raw_retry) if raw_retry and raw_retry > 0 else None
    is_rate = http_status == 429 or bool(codes & _RATE_LIMIT_CODES)
    if http_status == 402 or (codes & _QUOTA_CODES) or (is_rate and raw_retry is not None and raw_retry > SHORT_RATE_LIMIT_MAX_SECONDS):
        default_open = (
            quota_default_open_seconds
            if math.isfinite(quota_default_open_seconds) and quota_default_open_seconds > 0
            else QUOTA_DEFAULT_OPEN_SECONDS
        )
        reset = raw_retry if raw_retry and raw_retry > 0 else default_open
        return ClassifiedError("quota_exhausted", f"模型配额已耗尽或处于长时限流（预计约 {_format_duration_cn(reset)} 后恢复）{suffix}", "quota_exhausted", False, http_status, reset_seconds=reset)

    http_prefix = f"模型接口返回 HTTP {http_status}" if http_status not in (0, 200) else ""
    if is_content_policy_rejected(payload):
        return ClassifiedError(
            "permanent",
            f"{http_prefix or '模型接口因内容策略拒绝请求'}{suffix}",
            "input_rejected",
            False,
            http_status,
        )
    if is_rate:
        return ClassifiedError("rate_limit_short", f"{http_prefix or '模型接口流式返回限流错误'}{suffix}", "rate_limit_exceeded", True, http_status, retry_after=capped)
    if (codes & _PERMANENT_CODES) or (400 <= http_status < 500 and http_status not in (408, 409, 429)):
        is_media_status = http_status in (400, 415, 422) or (
            http_status == 200 and (raw_dict.get("status") == "failed" or bool(raw_dict.get("error")))
        )
        reason = "invalid_media" if is_media_status and is_invalid_media(payload) else "permanent_error"
        return ClassifiedError("permanent", f"{http_prefix or '模型接口返回不可重试错误'}{suffix}", reason, False, http_status)
    return ClassifiedError("transient", f"{http_prefix or '模型接口返回失败结果'}{suffix}", "http_error" if http_prefix else "failed_response", True, http_status, retry_after=capped)


@dataclass
class _EndpointLimiter:
    limit: int = 0
    active: int = 0
    queued: int = 0
    managed: bool = False
    _wake: asyncio.Event | None = None

    def notify(self) -> None:
        if self._wake is not None:
            self._wake.set()
            self._wake = None

    def wait_event(self) -> asyncio.Event:
        if self._wake is None:
            self._wake = asyncio.Event()
        return self._wake

    def set_limit(self, limit: int) -> None:
        normalized = max(0, limit)
        if normalized != self.limit:
            self.limit = normalized
            self.notify()


@dataclass
class _RouteState:
    cooldown_until: float = 0.0
    rate_limit_until: float = 0.0
    cooldown_set_at: float = 0.0
    hard_open: bool = False
    reason: str = ""
    rate_limit_reason: str = ""
    reset_at_wall: float | None = None
    consecutive_failures: int = 0
    provider_name: str = ""

    def hard_remaining(self, now: float) -> float:
        return max(0.0, self.cooldown_until - now) if self.hard_open else 0.0

    def soft_remaining(self, now: float) -> float:
        return max(0.0, self.rate_limit_until - now)

    def total_remaining(self, now: float) -> float:
        return max(self.hard_remaining(now), self.soft_remaining(now))

    def effective_reason(self, now: float) -> str:
        if self.hard_remaining(now) > 0.0:
            return self.reason
        if self.soft_remaining(now) > 0.0:
            return self.rate_limit_reason or "rate_limit_short"
        return ""

    def set_hard_cooldown(self, seconds: float, *, reason: str, extend_only: bool = True) -> float:
        now = time.monotonic()
        prev_rem = self.hard_remaining(now)
        new_until = now + seconds
        if extend_only and prev_rem > 0.0 and self.cooldown_until >= new_until:
            return prev_rem
        self.cooldown_set_at = max(self.cooldown_set_at, now)
        self.cooldown_until = new_until
        self.hard_open = True
        self.reason = reason
        rem = max(0.0, self.cooldown_until - now)
        self.reset_at_wall = time.time() + rem
        return rem

    def set_soft_rate_limit(self, seconds: float, *, reason: str = "rate_limit_short") -> float:
        now = time.monotonic()
        self.cooldown_set_at = max(self.cooldown_set_at, now)
        self.rate_limit_until = max(self.rate_limit_until, now + seconds)
        self.rate_limit_reason = reason
        return max(0.0, self.rate_limit_until - now)


class ProviderCoordinator:
    """按端点可选 asyncio.Event 动态并发限制与按精确路由 cooldown_until 冷却协调器。"""

    def __init__(self) -> None:
        self._endpoints: dict[str, _EndpointLimiter] = {}
        self._routes: dict[RouteKey, _RouteState] = {}
        self._provider_sigs: Mapping[str, tuple[object, ...]] = {}

    @staticmethod
    def endpoint_key(endpoint: ProviderSettings | str) -> str:
        return sanitize_endpoint_url(endpoint) if isinstance(endpoint, str) else endpoint.sanitized_endpoint_base()

    @classmethod
    def model_key(cls, endpoint: ProviderSettings | ModelEndpoint | str, model: str = "") -> RouteKey:
        base = cls.endpoint_key(endpoint)
        if isinstance(endpoint, ModelEndpoint):
            return (endpoint.provider_name or base, base, endpoint.protocol, model.strip() or endpoint.model.strip())
        return (base, base, endpoint.protocol if isinstance(endpoint, ProviderSettings) else "", model.strip())

    def _route(self, endpoint: ProviderSettings | ModelEndpoint | str, model: str = "") -> _RouteState:
        state = self._routes.setdefault(
            self.model_key(endpoint, model),
            _RouteState(provider_name=endpoint.provider_name if isinstance(endpoint, ModelEndpoint) else ""),
        )
        if isinstance(endpoint, ModelEndpoint) and endpoint.provider_name and not state.provider_name:
            state.provider_name = endpoint.provider_name
        return state

    def _route_label(
        self, endpoint: ProviderSettings | ModelEndpoint | str, model: str = ""
    ) -> str:
        key = self.model_key(endpoint, model)
        state = self._routes.get(key)
        prefix = (state.provider_name if state and state.provider_name else "") or key[1]
        return f"{prefix}/{key[3] or '*'}"

    @staticmethod
    def _make_circuit_error(state: _RouteState, label: str, rem: float) -> CircuitOpenError:
        return CircuitOpenError(
            f"模型 {label} 处于冷却中（{state.reason or 'cooldown'}，预计约 {_format_duration_cn(rem)} 后恢复）",
            reason=state.reason or "cooldown",
            error_class="quota_exhausted" if state.reason == "quota_exhausted" else "transient",
            remaining_seconds=rem,
        )

    def cooldown_remaining(self, endpoint: ProviderSettings | ModelEndpoint | str, model: str = "") -> float:
        state = self._routes.get(self.model_key(endpoint, model))
        return state.total_remaining(time.monotonic()) if state else 0.0

    def is_cooling_down(self, endpoint: ProviderSettings | ModelEndpoint | str, model: str = "") -> bool:
        return self.cooldown_remaining(endpoint, model) > 0.0

    def is_circuit_open(self, endpoint: ProviderSettings | ModelEndpoint | str, model: str = "") -> bool:
        state = self._routes.get(self.model_key(endpoint, model))
        return bool(state and state.hard_remaining(time.monotonic()) > 0.0)

    def circuit_open_error(
        self, endpoint: ProviderSettings | ModelEndpoint | str, model: str = ""
    ) -> CircuitOpenError | None:
        state = self._routes.get(self.model_key(endpoint, model))
        if state is None:
            return None
        rem = state.hard_remaining(time.monotonic())
        if rem <= 0.0:
            return None
        return self._make_circuit_error(state, self._route_label(endpoint, model), rem)

    def is_available(self, endpoint: ProviderSettings | ModelEndpoint | str, model: str = "") -> bool:
        return self.cooldown_remaining(endpoint, model) <= 0.0

    def record_rate_limit(
        self, endpoint: ProviderSettings | ModelEndpoint | str, delay_seconds: float,
        *, model: str = "", trip_breaker: bool = False,
    ) -> float:
        if delay_seconds <= 0.0 or not math.isfinite(delay_seconds):
            return 0.0
        capped = min(RATE_LIMIT_COOLDOWN_CAP_SECONDS, delay_seconds)
        state = self._route(endpoint, model)
        if trip_breaker:
            return state.set_hard_cooldown(capped, reason="rate_limit_short", extend_only=True)
        return state.set_soft_rate_limit(capped, reason="rate_limit_short")

    def record_quota_exhausted(
        self, endpoint: ProviderSettings | ModelEndpoint | str, reset_seconds: float | None = None,
        *, model: str = "", reason: str = "quota_exhausted",
    ) -> float:
        default_open = (
            endpoint.quota_cooldown_seconds
            if isinstance(endpoint, ProviderSettings)
            and math.isfinite(endpoint.quota_cooldown_seconds)
            and endpoint.quota_cooldown_seconds > 0
            else QUOTA_DEFAULT_OPEN_SECONDS
        )
        if reset_seconds and math.isfinite(reset_seconds) and reset_seconds > 0:
            effective = max(min(60.0, default_open), reset_seconds)
        else:
            effective = default_open
        state = self._route(endpoint, model)
        state.consecutive_failures += 1
        return state.set_hard_cooldown(effective, reason=reason, extend_only=True)

    def record_transient_failure(
        self, endpoint: ProviderSettings | ModelEndpoint | str, *,
        model: str = "", reason: str = "upstream_errors", trip_breaker: bool = True,
    ) -> bool:
        state = self._route(endpoint, model)
        state.consecutive_failures += 1
        if trip_breaker and state.consecutive_failures >= TRANSIENT_BREAKER_THRESHOLD:
            state.set_hard_cooldown(TRANSIENT_BREAKER_SECONDS, reason=reason, extend_only=True)
            return True
        return False

    def record_success(self, endpoint: ProviderSettings | ModelEndpoint | str, started_at: float, *, model: str = "") -> None:
        key = self.model_key(endpoint, model)
        if (state := self._routes.get(key)) is not None and started_at >= state.cooldown_set_at:
            self._routes[key] = _RouteState(provider_name=state.provider_name)

    def reset_circuit(self, *, provider: str = "", endpoint: str = "", protocol: str = "", model: str = "") -> int:
        tp, te, tpr, tm = provider.strip(), sanitize_endpoint_url(endpoint) if endpoint.strip() else "", protocol.strip(), model.strip()
        removed = [
            key for key, st in self._routes.items()
            if not (
                (tp and (st.provider_name or (key[0] if key[0] != key[1] else "")) != tp and key[0] != tp)
                or (te and key[1] != te) or (tpr and key[2] != tpr) or (tm and key[3] != tm)
            )
        ]
        for key in removed:
            del self._routes[key]
        return len(removed)

    def reset_all_circuits(self) -> int:
        return self.reset_circuit()

    def _group_limits(self, providers: Iterable[ProviderSettings]) -> dict[str, int]:
        buckets: dict[str, list[int]] = {}
        for prov in providers:
            if base := self.endpoint_key(prov):
                buckets.setdefault(base, []).append(max(0, prov.max_concurrent_requests))
        return {base: min((v for v in vals if v > 0), default=0) for base, vals in buckets.items()}

    def sync_limits(self, providers: Iterable[ProviderSettings]) -> None:
        for base, limit in self._group_limits(providers).items():
            if (lim := self._endpoints.get(base)) is not None:
                lim.set_limit(limit)

    def sync_providers(self, providers: Mapping[str, ProviderSettings]) -> None:
        limits = self._group_limits(providers.values())
        new_sigs = {
            name: (p.endpoint_base(), p.protocol, p.api_key, p.proxy or "", tuple(sorted((k.lower(), v) for k, v in p.headers.items())))
            for name, p in providers.items()
        }
        changed = {n for n, s in new_sigs.items() if (prev := self._provider_sigs.get(n)) is not None and prev != s}
        self._provider_sigs = new_sigs
        for base, limit in limits.items():
            lim = self._endpoints.setdefault(base, _EndpointLimiter())
            lim.managed = True
            lim.set_limit(limit)
        for key in [k for k in self._routes if k[0] in changed or (k[0] not in providers and k[1] not in limits)]:
            del self._routes[key]
        for base in [b for b, lim in self._endpoints.items() if b not in limits and lim.active == 0 and lim.queued == 0]:
            del self._endpoints[base]

    def status(self) -> JsonObject:
        now = time.monotonic()
        wall_now = time.time()
        endpoints_view: JsonObject = {
            key: {
                "active": lim.active, "limit": lim.limit, "queued": lim.queued,
                "cooldown_remaining": round(max((st.total_remaining(now) for (_, b, _, _), st in self._routes.items() if b == key), default=0.0), 2),
            }
            for key, lim in self._endpoints.items()
        }
        models_view: list[JsonValue] = []
        for (scope, base, protocol, model), st in sorted(self._routes.items()):
            hard_rem = st.hard_remaining(now)
            soft_rem = st.soft_remaining(now)
            rem = max(hard_rem, soft_rem)
            reset_at = (
                st.reset_at_wall
                if hard_rem > 0.0 and hard_rem >= soft_rem
                else (wall_now + soft_rem if rem > 0.0 else None)
            )
            models_view.append(
                {
                    "endpoint": base, "provider": st.provider_name or (scope if scope != base else ""),
                    "protocol": protocol, "model": model,
                    "state": "open" if hard_rem > 0.0 else "closed",
                    "reason": st.effective_reason(now),
                    "cooldown_remaining": round(rem, 2),
                    "reset_at": reset_at,
                    "consecutive_failures": st.consecutive_failures,
                }
            )
        return {"endpoints": endpoints_view, "models": models_view}

    @classmethod
    def _check_cooldown(cls, state: _RouteState, label: str) -> float:
        now = time.monotonic()
        hard_rem = state.hard_remaining(now)
        if state.hard_open and hard_rem <= 0.0:
            state.hard_open, state.consecutive_failures = False, 0
            state.reason = ""
            state.reset_at_wall = None
        if hard_rem > 0.0:
            raise cls._make_circuit_error(state, label, hard_rem)
        return state.soft_remaining(now)

    @asynccontextmanager
    async def acquire(self, config: ProviderSettings | ModelEndpoint, kind: RequestKind = "model") -> AsyncIterator[float]:
        _ = kind
        base = self.endpoint_key(config)
        lim = self._endpoints.setdefault(base, _EndpointLimiter())
        if not lim.managed:
            lim.set_limit(config.max_concurrent_requests)
        state = self._route(config)
        label = f"{state.provider_name or base}/{self.model_key(config)[3] or '*'}"
        counted = False
        try:
            while True:
                if (wait := self._check_cooldown(state, label)) > 0.0:
                    await asyncio.sleep(wait)
                    continue
                if lim.limit > 0 and lim.active >= lim.limit:
                    ev = lim.wait_event()
                    lim.queued += 1
                    try:
                        await ev.wait()
                    finally:
                        lim.queued = max(0, lim.queued - 1)
                    continue
                lim.active, counted = lim.active + 1, True
                break
            yield time.monotonic()
        finally:
            if counted:
                lim.active = max(0, lim.active - 1)
                lim.notify()
