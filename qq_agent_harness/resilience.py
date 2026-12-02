"""上游错误语义分类、按路由隔离的健康熔断器与请求并发优先级调度。"""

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
from urllib.parse import urlsplit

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
CircuitKey = tuple[str, str, str, str]  # (provider_scope, sanitized_base, protocol, model)

COMPACTION_MAX_RETRIES = 2
IDLE_COMPACTION_MAX_RETRIES = 2

SHORT_RATE_LIMIT_MAX_SECONDS = 120.0
RATE_LIMIT_COOLDOWN_CAP_SECONDS = 60.0
QUOTA_PROBE_MAX_SECONDS = 900.0
QUOTA_DEFAULT_OPEN_SECONDS = 600.0
TRANSIENT_BREAKER_THRESHOLD = 5
TRANSIENT_BREAKER_SECONDS = 30.0
TRANSIENT_FAILURE_DECAY_SECONDS = 300.0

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
        "unauthenticated",
        "permission_error",
        "permission_denied",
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

# 明确指向日配额/余额/账号池耗尽的短语（即使 HTTP 400/403 亦应触发熔断与回落）。
_HARD_QUOTA_PHRASES = (
    "daily limit",
    "per day",
    "per_day",
    "per_user_per_day",
    "all available accounts",
    "insufficient quota",
    "credit balance is too low",
    "billing hard limit",
    "billing limit",
    "account is out of credits",
)

# 广义配额词：若文本携带明确短时等待（<=120s）或 per-minute/rpm/tpm 线索，按短限流处理而非长熔断。
_SOFT_QUOTA_PHRASES = (
    "generate_content_tokens_per_model_per_user",
    "exceeded your current quota",
    "quota exceeded",
)

_SHORT_WINDOW_HINTS = (
    "per minute",
    "per_minute",
    "per second",
    "per_second",
    "requests per minute",
    "tokens per minute",
    "rpm",
    "tpm",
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
    r"(?:(?:retry|try\s+again)\s+(?:in|after)|wait|resets?\s+in)\s+"
    r"(?:(?P<h>\d+(?:\.\d+)?)\s*(?:hours?|hrs?|h(?![a-z]))\s*)?"
    r"(?:(?P<m>\d+(?:\.\d+)?)\s*(?:minutes?|mins?|m(?![a-z]))\s*)?"
    r"(?:(?P<s>\d+(?:\.\d+)?)\s*(?:seconds?|secs?|s(?![a-z])))?",
    re.IGNORECASE,
)

_ISO_AVAILABLE_RE = re.compile(
    r"(?:earliest\s+available\s+at|available\s+at|resets?\s+at)\s+"
    r"(?P<iso>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))",
    re.IGNORECASE,
)


def sanitize_endpoint_url(url: str) -> str:
    """剥离 URL 中的 userinfo、查询参数与片段，并统一裸域名 /v1 规范，防止凭据泄漏到展示与日志。"""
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
    path = parsed.path.rstrip("/")
    if not path:
        path = "/v1"
    return f"{parsed.scheme}://{netloc}{path}"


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
    """目标路由熔断器打开，快速拒绝请求以便切换回落或跳过后台压缩。"""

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
    """短时退避使用的 Retry-After（上限 60 秒；<=0 时回退指数退避）。"""
    raw = parse_retry_after_raw(value)
    if raw is None or raw <= 0.0:
        return None
    return min(RATE_LIMIT_COOLDOWN_CAP_SECONDS, raw)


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


def _extract_error_fields(payload: JsonValue | None) -> tuple[JsonObject, set[str], str]:
    """兼容 dict error、字符串 error、顶层平铺字段与 Gemini 数组错误体，仅返回结构化字段。"""
    data: JsonObject = {}
    if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        data = payload[0]
    elif isinstance(payload, dict):
        data = payload
    error_obj = data.get("error")
    error_dict: JsonObject = {}
    raw_message = ""
    if isinstance(error_obj, dict):
        error_dict = error_obj
        if isinstance(msg := error_dict.get("message"), str):
            raw_message = msg
    elif isinstance(error_obj, str):
        raw_message = error_obj
    else:
        error_dict = data
        if isinstance(msg := data.get("message"), str):
            raw_message = msg
    codes: set[str] = set()
    for src in (error_dict, data):
        for key in ("code", "type", "status"):
            if isinstance(value := src.get(key), str) and value.strip():
                codes.add(value.strip()[:128].lower())
    # 移除纯响应状态词，避免干扰错误码集合。
    codes.discard("failed")
    codes.discard("error")
    normalized_data: JsonObject = data if isinstance(data.get("error"), dict) else {"error": error_dict}
    return normalized_data, codes, raw_message


def is_context_overflow(data: JsonValue) -> bool:
    _, codes, raw_message = _extract_error_fields(data)
    if codes & _OVERFLOW_CODES:
        return True
    message = raw_message[:4096].lower()
    return any(phrase in message for phrase in _OVERFLOW_PHRASES)


def permanent_request_error(data: JsonValue) -> bool:
    _, codes, _ = _extract_error_fields(data)
    return bool(codes & (_PERMANENT_CODES | _QUOTA_CODES))


def retry_delay(retry: int, retry_after: float | None) -> float:
    if retry_after is not None and math.isfinite(retry_after) and retry_after > 0.0:
        return retry_after
    return min(30.0, 2.0 ** min(retry - 1, 5))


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
    payload: JsonValue | None = None,
) -> ClassifiedError:
    """统一分类 HTTP 错误与 HTTP 200 SSE 流内错误帧，输出脱敏分类结果。"""
    data_obj = payload[0] if isinstance(payload, list) and payload and isinstance(payload[0], dict) else payload
    raw_dict: JsonObject = data_obj if isinstance(data_obj, dict) else {}
    norm_data, codes, raw_message = _extract_error_fields(payload)
    msg_lower = raw_message[:4096].lower()
    details = remote_error_metadata(norm_data)
    suffix = f"；{details}" if details else ""

    # 1. 上下文溢出优先识别（兼容 Responses status=failed 与 Chat Completions SSE error 帧）
    if (
        http_status in (400, 422)
        or (http_status == 200 and (raw_dict.get("status") == "failed" or bool(raw_dict.get("error"))))
    ) and is_context_overflow(payload):
        return ClassifiedError(
            error_class="context_overflow",
            message="模型接口报告输入上下文超过窗口",
            reason="context_overflow",
            retryable=False,
            http_status=http_status,
        )

    raw_retry_after = parse_retry_after_raw(_header_get(headers, "retry-after"))
    hint_seconds = parse_duration_hint(raw_message) if raw_message else None
    is_rate_code = bool(codes & _RATE_LIMIT_CODES)
    is_quota_code = bool(codes & _QUOTA_CODES)
    is_hard_quota = any(phrase in msg_lower for phrase in _HARD_QUOTA_PHRASES)
    is_soft_quota = any(phrase in msg_lower for phrase in _SOFT_QUOTA_PHRASES)
    has_short_window_hint = any(phrase in msg_lower for phrase in _SHORT_WINDOW_HINTS)

    positive_waits = [v for v in (raw_retry_after, hint_seconds) if v is not None and v > 0.0]
    longest_wait = max(positive_waits) if positive_waits else None
    long_wait_detected = longest_wait is not None and longest_wait > SHORT_RATE_LIMIT_MAX_SECONDS
    explicit_short_wait = (
        longest_wait is not None and longest_wait <= SHORT_RATE_LIMIT_MAX_SECONDS
    )

    # 2. 长时 / 日配额耗尽：绝不盲目短退避重试
    # 若仅命中广义 quota 词但明确给出了短时等待或每分钟限流提示，则降级为短时限流。
    soft_quota_is_exhausted = (
        is_soft_quota
        and (http_status in (200, 402, 429, 503) or is_rate_code)
        and not explicit_short_wait
        and not has_short_window_hint
    )
    if (
        is_quota_code
        or is_hard_quota
        or soft_quota_is_exhausted
        or ((http_status == 429 or is_rate_code) and long_wait_detected)
    ):
        reset_seconds = longest_wait if longest_wait is not None else QUOTA_DEFAULT_OPEN_SECONDS
        wait_label = _format_duration_cn(reset_seconds)
        return ClassifiedError(
            error_class="quota_exhausted",
            message=f"模型配额已耗尽或处于长时限流（预计约 {wait_label} 后恢复）{suffix}",
            reason="quota_exhausted",
            retryable=False,
            http_status=http_status,
            reset_seconds=reset_seconds,
        )

    # 3. 短时限流（含 HTTP 429、HTTP 200 SSE 流内 rate_limit_exceeded 及降级后的短时配额限流）
    if http_status == 429 or is_rate_code or (is_soft_quota and (explicit_short_wait or has_short_window_hint)):
        capped_retry = (
            min(RATE_LIMIT_COOLDOWN_CAP_SECONDS, longest_wait)
            if longest_wait is not None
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
            if raw_retry_after is not None and raw_retry_after > 0.0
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
    managed: bool = False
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
    last_failure_at: float = 0.0
    probe_in_flight: bool = False
    probe_token: int = 0
    provider_name: str = ""


class AcquireLease:
    """由 ProviderCoordinator.acquire() 签发的单次请求租约，在块内原子上报执行结果。"""

    def __init__(
        self,
        coordinator: ProviderCoordinator,
        config: ProviderSettings | ModelEndpoint,
        *,
        started_at: float,
        probe_circuit: _ModelCircuit | None,
        probe_token: int,
    ) -> None:
        self._coordinator = coordinator
        self._config = config
        self.started_at = started_at
        self.is_probe = probe_circuit is not None
        self._probe_circuit = probe_circuit
        self._probe_token = probe_token
        self.settled = False

    def record_success(self) -> None:
        self.settled = True
        self._coordinator.record_success(
            self._config,
            self.started_at,
            probe_circuit=self._probe_circuit,
            probe_token=self._probe_token,
        )

    def record_quota_exhausted(
        self, reset_seconds: float | None = None, *, reason: str = "quota_exhausted"
    ) -> float:
        self.settled = True
        return self._coordinator.record_quota_exhausted(
            self._config,
            reset_seconds,
            reason=reason,
            probe_circuit=self._probe_circuit,
            probe_token=self._probe_token,
        )

    def record_rate_limit(
        self, delay_seconds: float, *, trip_breaker: bool = True
    ) -> float:
        self.settled = True
        return self._coordinator.record_rate_limit(
            self._config,
            delay_seconds,
            probe_circuit=self._probe_circuit,
            probe_token=self._probe_token,
            trip_breaker=trip_breaker,
        )

    def record_transient_failure(
        self, *, reason: str = "upstream_errors", trip_breaker: bool = True
    ) -> bool:
        self.settled = True
        return self._coordinator.record_transient_failure(
            self._config,
            reason=reason,
            probe_circuit=self._probe_circuit,
            probe_token=self._probe_token,
            trip_breaker=trip_breaker,
        )


def _provider_conn_signature(provider: ProviderSettings) -> tuple[object, ...]:
    return (
        provider.endpoint_base(),
        provider.protocol,
        provider.api_key,
        provider.proxy or "",
        tuple(sorted((k.lower(), v) for k, v in provider.headers.items())),
    )


def _probe_reopen_delay(circuit: _ModelCircuit) -> float:
    if circuit.reason == "quota_exhausted" and circuit.reset_at_wall is not None:
        rem_wall = circuit.reset_at_wall - time.time()
        return min(QUOTA_PROBE_MAX_SECONDS, max(60.0, rem_wall))
    return TRANSIENT_BREAKER_SECONDS


class ProviderCoordinator:
    """跨会话/子代理共享的服务商并发槽位与按 (provider, endpoint, protocol, model) 隔离的健康熔断器。"""

    def __init__(self) -> None:
        self._endpoints: dict[str, _EndpointSlot] = {}
        self._circuits: dict[CircuitKey, _ModelCircuit] = {}
        self._provider_signatures: dict[str, tuple[object, ...]] = {}

    @staticmethod
    def endpoint_key(endpoint: ProviderSettings | str) -> str:
        if isinstance(endpoint, str):
            return sanitize_endpoint_url(endpoint)
        return endpoint.sanitized_endpoint_base()

    @classmethod
    def model_key(
        cls, endpoint: ProviderSettings | ModelEndpoint | str, model: str = ""
    ) -> CircuitKey:
        base = cls.endpoint_key(endpoint)
        resolved_model = model.strip()
        provider_scope = base
        protocol = ""
        if isinstance(endpoint, ModelEndpoint):
            if not resolved_model:
                resolved_model = endpoint.model.strip()
            if endpoint.provider_name:
                provider_scope = endpoint.provider_name
            protocol = endpoint.protocol
        elif isinstance(endpoint, ProviderSettings):
            protocol = endpoint.protocol
        return (provider_scope, base, protocol, resolved_model)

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
        scope, base, protocol, name = self.model_key(endpoint, model)
        candidate_keys: list[CircuitKey] = [(scope, base, protocol, name)]
        if name:
            candidate_keys.append((scope, base, protocol, ""))
            if scope != base:
                candidate_keys.append((base, base, protocol, ""))
            if protocol:
                candidate_keys.append((base, base, "", ""))
        elif protocol and scope != base:
            candidate_keys.append((base, base, protocol, ""))
            candidate_keys.append((base, base, "", ""))
        result: list[_ModelCircuit] = []
        seen_ids: set[int] = set()
        for key in candidate_keys:
            if (circuit := self._circuits.get(key)) is not None and id(circuit) not in seen_ids:
                seen_ids.add(id(circuit))
                result.append(circuit)
        return result

    @staticmethod
    def _decay_stale_transient(circuit: _ModelCircuit, now: float) -> bool:
        """非配额类的瞬时异常超过静默恢复期且无在途探针时，自动清除陈旧故障状态。"""
        if circuit.probe_in_flight or circuit.reason == "quota_exhausted":
            return False
        if (
            circuit.state == "closed"
            and circuit.consecutive_failures == 0
            and circuit.cooldown_until <= now
        ):
            return False
        if circuit.state == "open" and now < circuit.probe_at:
            return False
        if circuit.cooldown_until > now:
            return False
        ref = max(circuit.last_failure_at, circuit.cooldown_set_at, circuit.probe_at)
        if ref > 0.0 and (now - ref) >= TRANSIENT_FAILURE_DECAY_SECONDS:
            circuit.state = "closed"
            circuit.reason = ""
            circuit.cooldown_until = 0.0
            circuit.probe_at = 0.0
            circuit.reset_at_wall = None
            circuit.consecutive_failures = 0
            circuit.last_failure_at = 0.0
            return True
        return False

    def cooldown_remaining(
        self, endpoint: ProviderSettings | ModelEndpoint | str, model: str = ""
    ) -> float:
        now = time.monotonic()
        remaining = 0.0
        for circuit in self._matching_circuits(endpoint, model):
            self._decay_stale_transient(circuit, now)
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
            self._decay_stale_transient(circuit, now)
            if circuit.state == "open" and now < circuit.probe_at:
                return True
            if circuit.state == "half_open" and circuit.probe_in_flight:
                return True
        return False

    def is_available(
        self, endpoint: ProviderSettings | ModelEndpoint | str, model: str = ""
    ) -> bool:
        """当前路由是否可立即尝试（未熔断，或熔断到达探针窗口且无在途探针）。"""
        now = time.monotonic()
        for circuit in self._matching_circuits(endpoint, model):
            self._decay_stale_transient(circuit, now)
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
        probe_circuit: _ModelCircuit | None = None,
        probe_token: int = 0,
        trip_breaker: bool = True,
    ) -> float:
        if delay_seconds <= 0.0 or not math.isfinite(delay_seconds):
            return 0.0
        now = time.monotonic()
        capped = min(RATE_LIMIT_COOLDOWN_CAP_SECONDS, delay_seconds)
        circuit = probe_circuit if probe_circuit is not None else self._circuit(endpoint, model)
        circuit.cooldown_set_at = now
        circuit.last_failure_at = now
        circuit.cooldown_until = max(circuit.cooldown_until, now + capped)
        if probe_circuit is not None and circuit.probe_token == probe_token:
            circuit.probe_in_flight = False
        elif probe_circuit is None:
            circuit.probe_in_flight = False
        if circuit.state == "half_open" and (circuit.reason == "quota_exhausted" or trip_breaker):
            circuit.state = "open"
            delay = (
                _probe_reopen_delay(circuit)
                if circuit.reason == "quota_exhausted"
                else max(capped, TRANSIENT_BREAKER_SECONDS)
            )
            circuit.probe_at = now + delay
            circuit.cooldown_until = max(circuit.cooldown_until, circuit.probe_at)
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
        probe_circuit: _ModelCircuit | None = None,
        probe_token: int = 0,
    ) -> float:
        now = time.monotonic()
        wall_now = time.time()
        effective_reset = (
            max(60.0, reset_seconds)
            if reset_seconds is not None and math.isfinite(reset_seconds) and reset_seconds > 0
            else QUOTA_DEFAULT_OPEN_SECONDS
        )
        probe_delay = min(effective_reset, QUOTA_PROBE_MAX_SECONDS)
        circuit = probe_circuit if probe_circuit is not None else self._circuit(endpoint, model)
        circuit.state = "open"
        circuit.reason = reason
        circuit.cooldown_set_at = now
        circuit.last_failure_at = now
        circuit.probe_at = now + probe_delay
        circuit.cooldown_until = circuit.probe_at
        circuit.reset_at_wall = wall_now + effective_reset
        if probe_circuit is None or circuit.probe_token == probe_token:
            circuit.probe_in_flight = False
        circuit.consecutive_failures += 1
        return probe_delay

    def record_transient_failure(
        self,
        endpoint: ProviderSettings | ModelEndpoint | str,
        *,
        model: str = "",
        reason: str = "upstream_errors",
        probe_circuit: _ModelCircuit | None = None,
        probe_token: int = 0,
        trip_breaker: bool = True,
    ) -> bool:
        now = time.monotonic()
        circuit = probe_circuit if probe_circuit is not None else self._circuit(endpoint, model)
        self._decay_stale_transient(circuit, now)
        circuit.consecutive_failures += 1
        circuit.last_failure_at = now
        if probe_circuit is None or circuit.probe_token == probe_token:
            circuit.probe_in_flight = False
        if circuit.state == "half_open":
            # 配额耗尽探针失败始终立即重开长熔断；瞬时异常在单模型仍有重试额度时不提前锁死。
            if circuit.reason == "quota_exhausted" or trip_breaker:
                circuit.state = "open"
                circuit.cooldown_set_at = now
                delay = _probe_reopen_delay(circuit)
                circuit.probe_at = now + delay
                circuit.cooldown_until = circuit.probe_at
                return True
            return False
        if trip_breaker and circuit.consecutive_failures >= TRANSIENT_BREAKER_THRESHOLD:
            circuit.state = "open"
            if circuit.reason != "quota_exhausted":
                circuit.reason = reason
                circuit.reset_at_wall = time.time() + TRANSIENT_BREAKER_SECONDS
            circuit.cooldown_set_at = now
            delay = _probe_reopen_delay(circuit)
            circuit.probe_at = now + delay
            circuit.cooldown_until = circuit.probe_at
            circuit.probe_in_flight = False
            return True
        return False

    def record_success(
        self,
        endpoint: ProviderSettings | ModelEndpoint | str,
        started_at: float,
        *,
        model: str = "",
        probe_circuit: _ModelCircuit | None = None,
        probe_token: int = 0,
    ) -> None:
        if probe_circuit is not None:
            if probe_circuit.probe_token != probe_token:
                return
            probe_circuit.state = "closed"
            probe_circuit.reason = ""
            probe_circuit.cooldown_until = 0.0
            probe_circuit.probe_at = 0.0
            probe_circuit.reset_at_wall = None
            probe_circuit.consecutive_failures = 0
            probe_circuit.last_failure_at = 0.0
            probe_circuit.probe_in_flight = False
            return
        key = self.model_key(endpoint, model)
        circuit = self._circuits.get(key)
        if circuit is not None and started_at >= circuit.cooldown_set_at:
            circuit.state = "closed"
            circuit.reason = ""
            circuit.cooldown_until = 0.0
            circuit.probe_at = 0.0
            circuit.reset_at_wall = None
            circuit.consecutive_failures = 0
            circuit.last_failure_at = 0.0
            circuit.probe_in_flight = False

    def reset_circuit(
        self,
        *,
        provider: str = "",
        endpoint: str = "",
        protocol: str = "",
        model: str = "",
    ) -> int:
        """手动清除匹配路由的熔断、冷却与失败计数；全空时重置全部路由。"""
        target_provider = provider.strip()
        target_endpoint = sanitize_endpoint_url(endpoint) if endpoint.strip() else ""
        target_protocol = protocol.strip()
        target_model = model.strip()
        reset_all = not (target_provider or target_endpoint or target_protocol or target_model)
        cleared = 0
        for key in list(self._circuits):
            scope, base, proto, name = key
            circuit = self._circuits[key]
            effective_provider = circuit.provider_name or (scope if scope != base else "")
            if not reset_all:
                if (
                    target_provider
                    and effective_provider != target_provider
                    and scope != target_provider
                ):
                    continue
                if target_endpoint and base != target_endpoint:
                    continue
                if target_protocol and proto != target_protocol:
                    continue
                if target_model and name != target_model:
                    continue
            # 先清空原对象并递增 probe_token 防止在途旧探针回写脏状态，再从记录表移除。
            circuit.state = "closed"
            circuit.reason = ""
            circuit.cooldown_until = 0.0
            circuit.cooldown_set_at = 0.0
            circuit.probe_at = 0.0
            circuit.reset_at_wall = None
            circuit.consecutive_failures = 0
            circuit.last_failure_at = 0.0
            circuit.probe_in_flight = False
            circuit.probe_token += 1
            del self._circuits[key]
            cleared += 1
        return cleared

    def reset_all_circuits(self) -> int:
        return self.reset_circuit()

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
        """同步端点并发上限，放宽或取消上限后立即唤醒排队请求。"""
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

    def sync_providers(self, providers: Mapping[str, ProviderSettings]) -> None:
        """配置启动/热重载同步：聚合并发上限、连接参数变更时清熔断、清理已删服务商残留状态。"""
        grouped: dict[str, list[int]] = {}
        new_sigs: dict[str, tuple[object, ...]] = {}
        active_provider_names = set(providers.keys())
        active_bases: set[str] = set()
        changed_providers: set[str] = set()

        for name, provider in providers.items():
            base = self.endpoint_key(provider)
            if base:
                active_bases.add(base)
                grouped.setdefault(base, []).append(max(0, provider.max_concurrent_requests))
            sig = _provider_conn_signature(provider)
            new_sigs[name] = sig
            prev_sig = self._provider_signatures.get(name)
            if prev_sig is not None and prev_sig != sig:
                changed_providers.add(name)

        self._provider_signatures = new_sigs

        for base, limits in grouped.items():
            slot = self._slot(base)
            slot.managed = True
            positives = [val for val in limits if val > 0]
            effective = min(positives) if positives else 0
            self._apply_limit(slot, effective)

        # 清理已删除或连接参数已变更服务商的旧熔断器。
        for key in list(self._circuits):
            scope, base, _proto, _model = key
            if scope in changed_providers:
                del self._circuits[key]
            elif scope not in active_provider_names and base not in active_bases:
                del self._circuits[key]

        # 清理不再存在且无在途请求的旧端点槽位。
        for base in list(self._endpoints):
            slot = self._endpoints[base]
            if base not in active_bases and slot.active == 0 and not slot.waiters:
                del self._endpoints[base]

    def status(self) -> JsonObject:
        now = time.monotonic()
        for circuit in self._circuits.values():
            self._decay_stale_transient(circuit, now)
        endpoints_view: JsonObject = {}
        for key, slot in self._endpoints.items():
            ep_cooldown = 0.0
            for (_scope, base, _proto, _model), circuit in self._circuits.items():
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
        for (scope, base, protocol, model), circuit in sorted(self._circuits.items()):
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
                    "provider": circuit.provider_name or (scope if scope != base else ""),
                    "protocol": protocol,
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
    ) -> AsyncIterator[AcquireLease]:
        base = self.endpoint_key(config)
        slot = self._slot(base)
        if not slot.managed:
            self._apply_limit(slot, config.max_concurrent_requests)
        exact_circuit = self._circuit(config)
        priority = REQUEST_PRIORITY.get(kind, 1)
        held = False
        probe_circuit: _ModelCircuit | None = None
        probe_token = 0
        lease: AcquireLease | None = None
        label_model = self.model_key(config)[3] or "*"
        label_prefix = exact_circuit.provider_name or base

        try:
            while True:
                # 1. 先检查是否明显处于熔断或短冷却，避免占用并发槽位空等。
                now = time.monotonic()
                matching = self._matching_circuits(config)
                short_wait = 0.0
                for circ in matching:
                    self._decay_stale_transient(circ, now)
                    if circ.state == "open":
                        rem = circ.probe_at - now
                        if rem > 0.0:
                            wait_label = _format_duration_cn(
                                max(
                                    rem,
                                    (circ.reset_at_wall - time.time())
                                    if circ.reset_at_wall
                                    else rem,
                                )
                            )
                            raise CircuitOpenError(
                                f"模型 {label_prefix}/{label_model} 已熔断"
                                f"（{circ.reason or 'circuit_open'}，预计约 {wait_label} 后恢复）",
                                reason=circ.reason or "circuit_open",
                                error_class=(
                                    "quota_exhausted"
                                    if circ.reason == "quota_exhausted"
                                    else "transient"
                                ),
                                remaining_seconds=rem,
                            )
                        if circ.probe_in_flight:
                            raise CircuitOpenError(
                                "模型正在执行熔断恢复探针，跳过并发拥塞",
                                reason=circ.reason or "half_open_busy",
                                error_class=(
                                    "quota_exhausted"
                                    if circ.reason == "quota_exhausted"
                                    else "transient"
                                ),
                                remaining_seconds=5.0,
                            )
                    elif circ.state == "half_open" and circ.probe_in_flight:
                        raise CircuitOpenError(
                            "模型正在执行熔断恢复探针，跳过并发拥塞",
                            reason=circ.reason or "half_open_busy",
                            error_class=(
                                "quota_exhausted"
                                if circ.reason == "quota_exhausted"
                                else "transient"
                            ),
                            remaining_seconds=5.0,
                        )
                    elif circ.cooldown_until > now:
                        short_wait = max(short_wait, circ.cooldown_until - now)

                if short_wait > 0.0:
                    if kind == "idle_compaction":
                        raise CircuitOpenError(
                            "模型处于限流冷却期，跳过本次闲时压缩",
                            reason="rate_limit_short",
                            error_class="rate_limit_short",
                            remaining_seconds=short_wait,
                        )
                    await asyncio.sleep(short_wait)
                    continue

                # 2. 获取端点并发槽位。
                await self._acquire_slot(slot, priority)
                held = True

                # 3. 拿到槽位后在无 await 临界区内复核全部匹配熔断器，并原子认领探针所有权。
                now = time.monotonic()
                matching = self._matching_circuits(config)
                recheck_short = 0.0
                claimed_probe: _ModelCircuit | None = None
                for circ in matching:
                    self._decay_stale_transient(circ, now)
                    if circ.state == "open":
                        rem = circ.probe_at - now
                        if rem > 0.0:
                            self._release_slot(slot)
                            held = False
                            wait_label = _format_duration_cn(
                                max(
                                    rem,
                                    (circ.reset_at_wall - time.time())
                                    if circ.reset_at_wall
                                    else rem,
                                )
                            )
                            raise CircuitOpenError(
                                f"模型 {label_prefix}/{label_model} 已熔断"
                                f"（{circ.reason or 'circuit_open'}，预计约 {wait_label} 后恢复）",
                                reason=circ.reason or "circuit_open",
                                error_class=(
                                    "quota_exhausted"
                                    if circ.reason == "quota_exhausted"
                                    else "transient"
                                ),
                                remaining_seconds=rem,
                            )
                        if circ.probe_in_flight:
                            self._release_slot(slot)
                            held = False
                            raise CircuitOpenError(
                                "模型正在执行熔断恢复探针，跳过并发拥塞",
                                reason=circ.reason or "half_open_busy",
                                error_class=(
                                    "quota_exhausted"
                                    if circ.reason == "quota_exhausted"
                                    else "transient"
                                ),
                                remaining_seconds=5.0,
                            )
                        if claimed_probe is None:
                            claimed_probe = circ
                    elif circ.state == "half_open":
                        if circ.probe_in_flight:
                            self._release_slot(slot)
                            held = False
                            raise CircuitOpenError(
                                "模型正在执行熔断恢复探针，跳过并发拥塞",
                                reason=circ.reason or "half_open_busy",
                                error_class=(
                                    "quota_exhausted"
                                    if circ.reason == "quota_exhausted"
                                    else "transient"
                                ),
                                remaining_seconds=5.0,
                            )
                        if claimed_probe is None:
                            claimed_probe = circ
                    elif circ.cooldown_until > now:
                        recheck_short = max(recheck_short, circ.cooldown_until - now)

                if claimed_probe is None and recheck_short > 0.0:
                    self._release_slot(slot)
                    held = False
                    if kind == "idle_compaction":
                        raise CircuitOpenError(
                            "模型处于限流冷却期，跳过本次闲时压缩",
                            reason="rate_limit_short",
                            error_class="rate_limit_short",
                            remaining_seconds=recheck_short,
                        )
                    await asyncio.sleep(recheck_short)
                    continue

                if claimed_probe is not None:
                    claimed_probe.state = "half_open"
                    claimed_probe.probe_in_flight = True
                    claimed_probe.probe_token += 1
                    probe_circuit = claimed_probe
                    probe_token = claimed_probe.probe_token
                break

            lease = AcquireLease(
                self,
                config,
                started_at=time.monotonic(),
                probe_circuit=probe_circuit,
                probe_token=probe_token,
            )
            yield lease
        finally:
            if (
                probe_circuit is not None
                and (lease is None or not lease.settled)
                and probe_circuit.probe_token == probe_token
                and probe_circuit.probe_in_flight
            ):
                probe_circuit.probe_in_flight = False
                if probe_circuit.state == "half_open":
                    # 探针被取消或发生未分类异常时按原原因安全退回 open，避免破坏配额恢复窗口或卡死在 half_open。
                    delay = _probe_reopen_delay(probe_circuit)
                    probe_circuit.state = "open"
                    probe_circuit.probe_at = time.monotonic() + delay
                    probe_circuit.cooldown_until = probe_circuit.probe_at
            if held:
                self._release_slot(slot)
