"""上游错误语义分类、按 (endpoint, model) 隔离的熔断器与请求并发优先级调度。"""

from __future__ import annotations

import asyncio
import math
import re
import time
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Literal

from .contracts import JsonObject, JsonValue
from .diagnostics import remote_error_metadata
from .settings import ModelEndpoint, ProviderSettings

RequestKind = Literal["model", "subagent", "compaction", "idle_compaction"]
ErrorClass = Literal[
    "transient",
    "rate_limit_short",
    "quota_exhausted",
    "context_overflow",
    "permanent",
]
CircuitState = Literal["closed", "open", "half_open"]

COMPACTION_MAX_RETRIES = 2
IDLE_COMPACTION_MAX_RETRIES = 1

SHORT_RATE_LIMIT_MAX_SECONDS = 120.0
RATE_LIMIT_COOLDOWN_CAP_SECONDS = 60.0
QUOTA_PROBE_MAX_SECONDS = 900.0
QUOTA_DEFAULT_OPEN_SECONDS = 600.0
TRANSIENT_BREAKER_THRESHOLD = 5
TRANSIENT_BREAKER_SECONDS = 30.0

REQUEST_PRIORITY: dict[RequestKind, int] = {
    "model": 0,
    "subagent": 1,
    "compaction": 2,
    "idle_compaction": 3,
}

_PERMANENT_CODES = frozenset(
    {
        "invalid_request_error",
        "invalid_request",
        "invalid_argument",
        "invalid_value",
        "authentication_error",
        "permission_error",
        "model_not_found",
        "unsupported_parameter",
        "content_filter",
        "content_policy_violation",
    }
)

_QUOTA_CODES = frozenset(
    {
        "insufficient_quota",
        "quota_exceeded",
        "daily_limit_exceeded",
        "billing_hard_limit_reached",
    }
)

_RATE_LIMIT_CODES = frozenset(
    {
        "rate_limit_exceeded",
        "rate_limited",
        "too_many_requests",
        "resource_exhausted",
    }
)

_QUOTA_PHRASES = (
    "daily limit",
    "per day",
    "per_day",
    "per_user_per_day",
    "generate_content_tokens_per_model_per_user",
    "exceeded your current quota",
    "quota exceeded",
    "all available accounts",
    "insufficient quota",
    "credit balance is too low",
    "billing hard limit",
)

_OVERFLOW_CODES = frozenset(
    {
        "context_length_exceeded",
        "context_window_exceeded",
        "max_context_length_exceeded",
    }
)

_OVERFLOW_PHRASES = (
    "maximum context length",
    "exceeds the context window",
    "context window exceeded",
    "input tokens exceed",
    "prompt is too long",
)

_DURATION_RE = re.compile(
    r"(?:retry\s+(?:in|after)|wait|reset\s+in)\s+"
    r"(?:(?P<h>\d+(?:\.\d+)?)h)?"
    r"(?:(?P<m>\d+(?:\.\d+)?)m(?!s))?"
    r"(?:(?P<s>\d+(?:\.\d+)?)s)?",
    re.IGNORECASE,
)

_ISO_AVAILABLE_RE = re.compile(
    r"(?:earliest\s+available\s+at|available\s+at|reset\s+at)\s+"
    r"(?P<iso>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))",
    re.IGNORECASE,
)


class ProviderError(RuntimeError):
    """可直接显示的、已脱敏的模型错误。"""


class ContextLimitError(ProviderError):
    pass


class CompactionError(ProviderError):
    pass


class ContextWindowExceeded(ProviderError):
    pass


class ModelRequestError(ProviderError):
    """请求边界产生的脱敏错误；包含统一语义分类，不泄露上游原始正文。"""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        error_class: ErrorClass = "transient",
        retryable: bool = False,
        http_status: int = 0,
        retry_after: float | None = None,
        reset_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.error_class: ErrorClass = error_class
        self.retryable = retryable
        self.http_status = http_status
        self.retry_after = retry_after
        self.reset_seconds = reset_seconds


class QuotaExhaustedError(ModelRequestError):
    """模型日配额耗尽或长时冷却，当前模型不可重试，应直接熔断或切换回落模型。"""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "quota_exhausted",
        http_status: int = 429,
        reset_seconds: float | None = None,
    ) -> None:
        super().__init__(
            message,
            reason=reason,
            error_class="quota_exhausted",
            retryable=False,
            http_status=http_status,
            retry_after=None,
            reset_seconds=reset_seconds,
        )


class CircuitOpenError(ModelRequestError):
    """目标 (endpoint, model) 熔断器打开，快速拒绝请求以便切换回落或跳过后台压缩。"""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "circuit_open",
        error_class: ErrorClass = "quota_exhausted",
        remaining_seconds: float = 0.0,
    ) -> None:
        super().__init__(
            message,
            reason=reason,
            error_class=error_class,
            retryable=False,
            http_status=0,
            retry_after=None,
            reset_seconds=remaining_seconds,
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
    """解析 Retry-After 头为未截断秒数，供区分短时限流与长时日配额耗尽。"""
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        seconds = float(stripped)
    except ValueError:
        try:
            date = parsedate_to_datetime(stripped)
            seconds = (date if date.tzinfo else date.replace(tzinfo=UTC)).timestamp() - time.time()
        except TypeError, ValueError, OverflowError:
            return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


def retry_after_seconds(value: str | None) -> float | None:
    """短时退避使用的 Retry-After（上限 60 秒）。"""
    raw = parse_retry_after_raw(value)
    return min(RATE_LIMIT_COOLDOWN_CAP_SECONDS, raw) if raw is not None else None


def parse_duration_hint(text: str) -> float | None:
    """从上游脱敏前的错误文本中仅提取等待时长数值（不保留原文）。"""
    if not text:
        return None
    sample = text[:4096]
    best: float | None = None
    for match in _DURATION_RE.finditer(sample):
        h_raw, m_raw, s_raw = match.group("h"), match.group("m"), match.group("s")
        if h_raw is None and m_raw is None and s_raw is None:
            continue
        total = (
            (float(h_raw) * 3600.0 if h_raw else 0.0)
            + (float(m_raw) * 60.0 if m_raw else 0.0)
            + (float(s_raw) if s_raw else 0.0)
        )
        if math.isfinite(total) and total > 0:
            best = max(best or 0.0, total)
    for match in _ISO_AVAILABLE_RE.finditer(sample):
        raw_iso = match.group("iso").replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(raw_iso)
            delta = dt.timestamp() - time.time()
            if math.isfinite(delta) and delta > 0:
                best = max(best or 0.0, delta)
        except ValueError:
            continue
    return best


def is_context_overflow(data: JsonObject) -> bool:
    error = data.get("error")
    if not isinstance(error, dict):
        return False
    codes = {
        value[:128].lower() for key in ("code", "type") if isinstance(value := error.get(key), str)
    }
    if codes & _OVERFLOW_CODES:
        return True
    message_value = error.get("message")
    message = message_value[:4096].lower() if isinstance(message_value, str) else ""
    return any(phrase in message for phrase in _OVERFLOW_PHRASES)


def permanent_request_error(data: JsonObject) -> bool:
    error = data.get("error")
    if not isinstance(error, dict):
        return False
    codes = {
        value[:128].lower() for key in ("code", "type") if isinstance(value := error.get(key), str)
    }
    return bool(codes & (_PERMANENT_CODES | _QUOTA_CODES))


def retry_delay(retry: int, retry_after: float | None) -> float:
    return retry_after if retry_after is not None else min(30.0, 2.0 ** min(retry - 1, 5))


def _header_get(headers: Mapping[str, str] | None, name: str) -> str | None:
    if not headers:
        return None
    target = name.lower()
    for k, v in headers.items():
        if k.lower() == target:
            return v
    return None


def classify_provider_error(
    http_status: int,
    headers: Mapping[str, str] | None = None,
    payload: JsonObject | None = None,
) -> ClassifiedError:
    """统一分类 HTTP 错误与 HTTP 200 SSE 流内错误帧，输出脱敏分类结果。"""
    data: JsonObject = payload if isinstance(payload, dict) else {}
    error_obj = data.get("error")
    error_dict = error_obj if isinstance(error_obj, dict) else {}
    codes = {
        value[:128].lower()
        for key in ("code", "type")
        if isinstance(value := error_dict.get(key), str)
    }
    raw_message = error_dict.get("message")
    msg_lower = raw_message[:4096].lower() if isinstance(raw_message, str) else ""
    details = remote_error_metadata(data)
    suffix = f"；{details}" if details else ""

    # 1. 上下文溢出优先识别
    if (
        http_status in (400, 422) or (http_status == 200 and data.get("status") == "failed")
    ) and is_context_overflow(data):
        return ClassifiedError(
            error_class="context_overflow",
            message="模型接口报告输入上下文超过窗口",
            reason="context_overflow",
            retryable=False,
            http_status=http_status,
        )

    raw_retry_after = parse_retry_after_raw(_header_get(headers, "retry-after"))
    hint_seconds = parse_duration_hint(raw_message) if isinstance(raw_message, str) else None
    is_rate_code = bool(codes & _RATE_LIMIT_CODES)
    is_quota_code = bool(codes & _QUOTA_CODES)
    is_quota_phrase = any(phrase in msg_lower for phrase in _QUOTA_PHRASES)

    # 2. 长时 / 日配额耗尽：绝不盲目短退避重试 10 分钟
    long_wait_detected = (
        (raw_retry_after is not None and raw_retry_after > SHORT_RATE_LIMIT_MAX_SECONDS)
        or (hint_seconds is not None and hint_seconds > SHORT_RATE_LIMIT_MAX_SECONDS)
    )
    if (
        is_quota_code
        or (is_quota_phrase and (http_status in (200, 402, 429, 503) or is_rate_code))
        or ((http_status == 429 or is_rate_code) and long_wait_detected)
    ):
        reset_candidates = [v for v in (raw_retry_after, hint_seconds) if v is not None and v > 0]
        reset_seconds = max(reset_candidates) if reset_candidates else QUOTA_DEFAULT_OPEN_SECONDS
        wait_label = _format_duration_cn(reset_seconds)
        return ClassifiedError(
            error_class="quota_exhausted",
            message=f"模型配额已耗尽或处于长时限流（预计约 {wait_label} 后恢复）{suffix}",
            reason="quota_exhausted",
            retryable=False,
            http_status=http_status,
            reset_seconds=reset_seconds,
        )

    # 3. 短时限流（含 HTTP 429 与 HTTP 200 SSE 流内 rate_limit_exceeded）
    if http_status == 429 or is_rate_code:
        short_candidates = [v for v in (raw_retry_after, hint_seconds) if v is not None]
        capped_retry = (
            min(RATE_LIMIT_COOLDOWN_CAP_SECONDS, max(0.0, max(short_candidates)))
            if short_candidates
            else None
        )
        prefix = (
            f"模型接口返回 HTTP {http_status}"
            if http_status and http_status != 200
            else "模型接口流式返回限流错误"
        )
        return ClassifiedError(
            error_class="rate_limit_short",
            message=f"{prefix}{suffix}",
            reason="rate_limit_exceeded",
            retryable=True,
            http_status=http_status,
            retry_after=capped_retry,
        )

    # 4. 永久客户端/参数/鉴权错误
    is_perm_code = bool(codes & _PERMANENT_CODES)
    if is_perm_code or (400 <= http_status < 500 and http_status not in (408, 409, 429)):
        prefix = (
            f"模型接口返回 HTTP {http_status}"
            if http_status and http_status != 200
            else "模型接口返回不可重试错误"
        )
        return ClassifiedError(
            error_class="permanent",
            message=f"{prefix}{suffix}",
            reason="permanent_error",
            retryable=False,
            http_status=http_status,
        )

    # 5. 短时临时错误（5xx / 408 / 409 / SSE 通用失败）
    prefix = (
        f"模型接口返回 HTTP {http_status}"
        if http_status and http_status != 200
        else "模型接口返回失败结果"
    )
    return ClassifiedError(
        error_class="transient",
        message=f"{prefix}{suffix}",
        reason="http_error" if http_status and http_status != 200 else "failed_response",
        retryable=True,
        http_status=http_status,
        retry_after=(
            min(RATE_LIMIT_COOLDOWN_CAP_SECONDS, raw_retry_after)
            if raw_retry_after is not None
            else None
        ),
    )


def _format_duration_cn(seconds: float) -> str:
    total = max(1, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours} 小时 {minutes} 分钟" if minutes else f"{hours} 小时"
    if minutes > 0:
        return f"{minutes} 分钟"
    return f"{secs} 秒"


@dataclass
class _ProviderWaiter:
    priority: int
    seq: int
    event: asyncio.Event
    granted: bool = False
    cancelled: bool = False


@dataclass
class _EndpointSlot:
    active: int = 0
    limit: int = 0
    seq: int = 0
    waiters: list[_ProviderWaiter] = field(default_factory=list)


@dataclass
class _ModelCircuit:
    state: CircuitState = "closed"
    reason: str = ""
    cooldown_until: float = 0.0
    cooldown_set_at: float = 0.0
    probe_at: float = 0.0
    reset_at_wall: float | None = None
    consecutive_failures: int = 0
    probe_in_flight: bool = False
    provider_name: str = ""


class ProviderCoordinator:
    """跨会话/子代理共享的服务商并发槽位与按 (endpoint, model) 隔离的健康熔断器。"""

    def __init__(self) -> None:
        self._endpoints: dict[str, _EndpointSlot] = {}
        self._circuits: dict[tuple[str, str], _ModelCircuit] = {}

    @staticmethod
    def endpoint_key(endpoint: ProviderSettings | str) -> str:
        if isinstance(endpoint, str):
            return endpoint.strip().rstrip("/")
        return endpoint.endpoint_base()

    @classmethod
    def model_key(
        cls, endpoint: ProviderSettings | ModelEndpoint | str, model: str = ""
    ) -> tuple[str, str]:
        base = cls.endpoint_key(endpoint)
        resolved_model = model.strip()
        if not resolved_model and isinstance(endpoint, ModelEndpoint):
            resolved_model = endpoint.model.strip()
        return (base, resolved_model)

    def _slot(self, endpoint: ProviderSettings | str) -> _EndpointSlot:
        key = self.endpoint_key(endpoint)
        slot = self._endpoints.get(key)
        if slot is None:
            slot = _EndpointSlot()
            self._endpoints[key] = slot
        return slot

    def _circuit(
        self, endpoint: ProviderSettings | ModelEndpoint | str, model: str = ""
    ) -> _ModelCircuit:
        key = self.model_key(endpoint, model)
        circuit = self._circuits.get(key)
        if circuit is None:
            circuit = _ModelCircuit(
                provider_name=endpoint.provider_name if isinstance(endpoint, ModelEndpoint) else ""
            )
            self._circuits[key] = circuit
        elif isinstance(endpoint, ModelEndpoint) and endpoint.provider_name and not circuit.provider_name:
            circuit.provider_name = endpoint.provider_name
        return circuit

    def _matching_circuits(
        self, endpoint: ProviderSettings | ModelEndpoint | str, model: str = ""
    ) -> list[_ModelCircuit]:
        base, name = self.model_key(endpoint, model)
        result: list[_ModelCircuit] = []
        if (exact := self._circuits.get((base, name))) is not None:
            result.append(exact)
        if name and (wildcard := self._circuits.get((base, ""))) is not None:
            result.append(wildcard)
        return result

    def cooldown_remaining(
        self, endpoint: ProviderSettings | ModelEndpoint | str, model: str = ""
    ) -> float:
        now = time.monotonic()
        remaining = 0.0
        for circuit in self._matching_circuits(endpoint, model):
            if circuit.state == "open":
                remaining = max(remaining, circuit.probe_at - now)
            remaining = max(remaining, circuit.cooldown_until - now)
        return max(0.0, remaining)

    def is_cooling_down(
        self, endpoint: ProviderSettings | ModelEndpoint | str, model: str = ""
    ) -> bool:
        return self.cooldown_remaining(endpoint, model) > 0.0

    def is_circuit_open(
        self, endpoint: ProviderSettings | ModelEndpoint | str, model: str = ""
    ) -> bool:
        now = time.monotonic()
        for circuit in self._matching_circuits(endpoint, model):
            if circuit.state == "open" and now < circuit.probe_at:
                return True
            if circuit.state == "half_open" and circuit.probe_in_flight:
                return True
        return False

    def is_available(
        self, endpoint: ProviderSettings | ModelEndpoint | str, model: str = ""
    ) -> bool:
        """当前模型是否可立即尝试（未熔断，或熔断到达探针窗口且无在途探针）。"""
        now = time.monotonic()
        for circuit in self._matching_circuits(endpoint, model):
            if circuit.state == "open":
                if now < circuit.probe_at or circuit.probe_in_flight:
                    return False
            elif circuit.state == "half_open" and circuit.probe_in_flight:
                return False
            elif circuit.cooldown_until > now:
                return False
        return True

    def record_rate_limit(
        self,
        endpoint: ProviderSettings | ModelEndpoint | str,
        delay_seconds: float,
        *,
        model: str = "",
    ) -> float:
        if delay_seconds <= 0.0 or not math.isfinite(delay_seconds):
            return 0.0
        now = time.monotonic()
        capped = min(RATE_LIMIT_COOLDOWN_CAP_SECONDS, delay_seconds)
        circuit = self._circuit(endpoint, model)
        circuit.cooldown_set_at = now
        circuit.cooldown_until = max(circuit.cooldown_until, now + capped)
        circuit.probe_in_flight = False
        if circuit.state == "half_open":
            circuit.state = "open"
            circuit.probe_at = circuit.cooldown_until
        if not circuit.reason:
            circuit.reason = "rate_limit_short"
        return max(0.0, circuit.cooldown_until - now)

    def record_quota_exhausted(
        self,
        endpoint: ProviderSettings | ModelEndpoint | str,
        reset_seconds: float | None = None,
        *,
        model: str = "",
        reason: str = "quota_exhausted",
    ) -> float:
        now = time.monotonic()
        wall_now = time.time()
        effective_reset = (
            max(60.0, reset_seconds)
            if reset_seconds is not None and math.isfinite(reset_seconds) and reset_seconds > 0
            else QUOTA_DEFAULT_OPEN_SECONDS
        )
        probe_delay = min(effective_reset, QUOTA_PROBE_MAX_SECONDS)
        circuit = self._circuit(endpoint, model)
        circuit.state = "open"
        circuit.reason = reason
        circuit.cooldown_set_at = now
        circuit.probe_at = now + probe_delay
        circuit.cooldown_until = circuit.probe_at
        circuit.reset_at_wall = wall_now + effective_reset
        circuit.probe_in_flight = False
        circuit.consecutive_failures += 1
        return probe_delay

    def record_transient_failure(
        self,
        endpoint: ProviderSettings | ModelEndpoint | str,
        *,
        model: str = "",
        reason: str = "upstream_errors",
    ) -> bool:
        now = time.monotonic()
        circuit = self._circuit(endpoint, model)
        circuit.consecutive_failures += 1
        if circuit.state == "half_open":
            circuit.state = "open"
            circuit.probe_in_flight = False
            circuit.cooldown_set_at = now
            delay = (
                min(QUOTA_PROBE_MAX_SECONDS, max(60.0, (circuit.reset_at_wall or 0) - time.time()))
                if circuit.reason == "quota_exhausted" and circuit.reset_at_wall
                else TRANSIENT_BREAKER_SECONDS
            )
            circuit.probe_at = now + delay
            circuit.cooldown_until = circuit.probe_at
            return True
        if circuit.consecutive_failures >= TRANSIENT_BREAKER_THRESHOLD:
            circuit.state = "open"
            circuit.reason = reason
            circuit.cooldown_set_at = now
            circuit.probe_at = now + TRANSIENT_BREAKER_SECONDS
            circuit.cooldown_until = circuit.probe_at
            circuit.reset_at_wall = time.time() + TRANSIENT_BREAKER_SECONDS
            circuit.probe_in_flight = False
            return True
        return False

    def record_success(
        self,
        endpoint: ProviderSettings | ModelEndpoint | str,
        started_at: float,
        *,
        model: str = "",
    ) -> None:
        key = self.model_key(endpoint, model)
        circuit = self._circuits.get(key)
        if circuit is not None and (
            started_at >= circuit.cooldown_set_at or circuit.state == "half_open"
        ):
            circuit.state = "closed"
            circuit.reason = ""
            circuit.cooldown_until = 0.0
            circuit.probe_at = 0.0
            circuit.reset_at_wall = None
            circuit.consecutive_failures = 0
            circuit.probe_in_flight = False

    def _dispatch_waiters(self, slot: _EndpointSlot) -> None:
        while (slot.limit <= 0 or slot.active < slot.limit) and slot.waiters:
            live = [w for w in slot.waiters if not w.cancelled and not w.granted]
            slot.waiters[:] = live
            if not live:
                break
            chosen = min(live, key=lambda w: (w.priority, w.seq))
            slot.waiters.remove(chosen)
            chosen.granted = True
            slot.active += 1
            chosen.event.set()

    def _apply_limit(self, slot: _EndpointSlot, limit: int) -> None:
        normalized = max(0, limit)
        prev = slot.limit
        slot.limit = normalized
        if slot.waiters and (normalized == 0 or (prev > 0 and normalized > prev)):
            self._dispatch_waiters(slot)

    def sync_limits(self, providers: Iterable[ProviderSettings]) -> None:
        """配置热重载时同步最新端点并发上限，放宽或取消上限后立即唤醒排队请求。"""
        grouped: dict[str, list[int]] = {}
        for provider in providers:
            key = self.endpoint_key(provider)
            if key:
                grouped.setdefault(key, []).append(max(0, provider.max_concurrent_requests))
        for key, limits in grouped.items():
            slot = self._endpoints.get(key)
            if slot is None:
                continue
            positives = [val for val in limits if val > 0]
            effective = min(positives) if positives else 0
            self._apply_limit(slot, effective)

    def status(self) -> JsonObject:
        now = time.monotonic()
        endpoints_view: JsonObject = {}
        for key, slot in self._endpoints.items():
            ep_cooldown = 0.0
            for (base, _model), circuit in self._circuits.items():
                if base == key:
                    ep_cooldown = max(
                        ep_cooldown,
                        circuit.probe_at - now if circuit.state == "open" else 0.0,
                        circuit.cooldown_until - now,
                    )
            endpoints_view[key] = {
                "active": slot.active,
                "limit": slot.limit,
                "queued": sum(1 for w in slot.waiters if not w.cancelled and not w.granted),
                "cooldown_remaining": round(max(0.0, ep_cooldown), 2),
            }
        models_view: list[JsonValue] = []
        for (base, model), circuit in sorted(self._circuits.items()):
            effective_state = circuit.state
            rem = 0.0
            if circuit.state == "open":
                rem = max(0.0, circuit.probe_at - now)
                if rem <= 0.0 and not circuit.probe_in_flight:
                    effective_state = "half_open"
            elif circuit.cooldown_until > now:
                rem = max(0.0, circuit.cooldown_until - now)
            models_view.append(
                {
                    "endpoint": base,
                    "provider": circuit.provider_name,
                    "model": model,
                    "state": effective_state,
                    "reason": circuit.reason if (effective_state != "closed" or rem > 0) else "",
                    "cooldown_remaining": round(rem, 2),
                    "reset_at": circuit.reset_at_wall,
                    "consecutive_failures": circuit.consecutive_failures,
                    "probe_in_flight": circuit.probe_in_flight,
                }
            )
        return {
            "endpoints": endpoints_view,
            "models": models_view,
        }

    async def _acquire_slot(self, slot: _EndpointSlot, priority: int) -> None:
        has_higher_or_equal = any(
            not w.cancelled and not w.granted and w.priority <= priority for w in slot.waiters
        )
        if (slot.limit <= 0 or slot.active < slot.limit) and not has_higher_or_equal:
            slot.active += 1
            return
        slot.seq += 1
        waiter = _ProviderWaiter(priority=priority, seq=slot.seq, event=asyncio.Event())
        slot.waiters.append(waiter)
        try:
            await waiter.event.wait()
        except BaseException:
            waiter.cancelled = True
            if waiter in slot.waiters:
                slot.waiters.remove(waiter)
            if waiter.granted:
                self._release_slot(slot)
            raise

    def _release_slot(self, slot: _EndpointSlot) -> None:
        slot.active = max(0, slot.active - 1)
        self._dispatch_waiters(slot)

    @asynccontextmanager
    async def acquire(
        self, config: ProviderSettings | ModelEndpoint, kind: RequestKind
    ) -> AsyncIterator[None]:
        base = self.endpoint_key(config)
        slot = self._slot(base)
        self._apply_limit(slot, config.max_concurrent_requests)
        circuit = self._circuit(config)
        priority = REQUEST_PRIORITY.get(kind, 1)
        held = False
        is_probe = False
        try:
            while True:
                now = time.monotonic()
                # 1. 熔断器打开检查
                if circuit.state == "open":
                    rem = circuit.probe_at - now
                    if rem > 0.0:
                        if circuit.reason == "quota_exhausted" or kind == "idle_compaction":
                            wait_label = _format_duration_cn(
                                max(
                                    rem,
                                    (circuit.reset_at_wall - time.time())
                                    if circuit.reset_at_wall
                                    else rem,
                                )
                            )
                            raise CircuitOpenError(
                                f"模型 {circuit.provider_name or base}/{self.model_key(config)[1] or '*'} "
                                f"已熔断（{circuit.reason}，预计约 {wait_label} 后恢复）",
                                reason=circuit.reason,
                                error_class=(
                                    "quota_exhausted"
                                    if circuit.reason == "quota_exhausted"
                                    else "transient"
                                ),
                                remaining_seconds=rem,
                            )
                        await asyncio.sleep(rem)
                        continue
                    if circuit.probe_in_flight:
                        raise CircuitOpenError(
                            "模型正在执行熔断恢复探针，跳过并发拥塞",
                            reason=circuit.reason or "half_open_busy",
                            error_class=(
                                "quota_exhausted"
                                if circuit.reason == "quota_exhausted"
                                else "transient"
                            ),
                            remaining_seconds=5.0,
                        )
                    circuit.state = "half_open"
                    circuit.probe_in_flight = True
                    is_probe = True
                elif circuit.state == "half_open" and circuit.probe_in_flight and not is_probe:
                    raise CircuitOpenError(
                        "模型正在执行熔断恢复探针，跳过并发拥塞",
                        reason=circuit.reason or "half_open_busy",
                        error_class=(
                            "quota_exhausted"
                            if circuit.reason == "quota_exhausted"
                            else "transient"
                        ),
                        remaining_seconds=5.0,
                    )

                # 2. 短时限流冷却等待
                short_wait = self.cooldown_remaining(config)
                if not is_probe and short_wait > 0.0:
                    if kind == "idle_compaction":
                        raise CircuitOpenError(
                            "模型处于限流冷却期，跳过本次闲时压缩",
                            reason="rate_limit_short",
                            error_class="rate_limit_short",
                            remaining_seconds=short_wait,
                        )
                    await asyncio.sleep(short_wait)
                    continue

                # 3. 端点并发槽位获取
                await self._acquire_slot(slot, priority)
                held = True

                # 重新校验是否在排队期间触发了新熔断/冷却
                if not is_probe:
                    if self.is_circuit_open(config) or self.cooldown_remaining(config) > 0.0:
                        self._release_slot(slot)
                        held = False
                        continue
                break
            yield
        finally:
            if is_probe and circuit.probe_in_flight:
                circuit.probe_in_flight = False
                if circuit.state == "half_open":
                    # 探针被取消或发生未分类异常时退回 open 短窗口，避免永久卡在 half_open
                    circuit.state = "open"
                    circuit.probe_at = time.monotonic() + TRANSIENT_BREAKER_SECONDS
                    circuit.cooldown_until = circuit.probe_at
            if held:
                self._release_slot(slot)
