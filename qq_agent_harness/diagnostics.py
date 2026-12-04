"""诊断日志与上游错误摘要脱敏：保留真实报错原因，剥离密钥、凭据与内嵌数据。"""

import json
import logging
import re
import traceback
from datetime import UTC, datetime
from pathlib import Path

from .contracts import JsonObject

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(?i)(data:[^;\s,]+(?:;[^;\s,]+)*;base64,)[A-Za-z0-9+/=_-]{24,}"),
        r"\1[REDACTED]",
    ),
    (re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^\s/@:]+:[^\s/@]+)@"), r"\1[REDACTED]@"),
    (
        re.compile(
            r"(?i)([?&](?:api[_-]?key|apikey|key|token|access[_-]?token|refresh[_-]?token|auth[_-]?token|secret|password|passwd|signature|sig)=)[^&\s\"'<>]+"
        ),
        r"\1[REDACTED]",
    ),
    (re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 [REDACTED]"),
    (
        re.compile(
            r"\b(?:(?:sk|pk|rk|ak)[-_][A-Za-z0-9._-]{8,}|AIza[A-Za-z0-9_-]{16,}"
            r"|gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}"
            r"|xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16})\b"
        ),
        "[REDACTED]",
    ),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|auth[_-]?token"
            r"|token|secret|password|passwd|authorization|cookie|x-goog-api-key|x-api-key)"
            r"\b(\s*[:=]\s*(?:(?:Bearer|Basic)\s+)?)(?!\[REDACTED\])(?:\"[^\"]*\"|'[^']*'|[^\s&,;}\]]+)"
        ),
        r"\1\2[REDACTED]",
    ),
)
_SAFE_CODE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_SAFE_PARAM_RE = re.compile(r"^[A-Za-z0-9_.\[\]-]{1,100}$")
_ERROR_MESSAGE_MAX_CHARS = 300


def sanitize_error_message(text: str, *, max_chars: int = _ERROR_MESSAGE_MAX_CHARS) -> str:
    """脱敏上游错误文本中的密钥/Token/内嵌 base64 并做长度收口。"""
    cleaned = " ".join(text.split())
    if not cleaned:
        return ""
    for pattern, repl in _SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    if max_chars > 0 and len(cleaned) > max_chars:
        return cleaned[:max_chars].rstrip() + "…"
    return cleaned


def remote_error_metadata(data: JsonObject, *, max_message_chars: int = _ERROR_MESSAGE_MAX_CHARS) -> str:
    """提取协议错误码、字段名及脱敏后的 error.message 摘要，供排障日志与模型决策使用。"""
    error = data.get("error")
    if isinstance(error, str):
        return sanitize_error_message(error, max_chars=max_message_chars)
    if not isinstance(error, dict):
        return ""
    parts: list[str] = []
    seen_lower: set[str] = set()
    for key in ("code", "type"):
        value = error.get(key)
        if isinstance(value, str):
            stripped = value.strip()
            lowered = stripped.lower()
            if (
                stripped
                and lowered not in ("error", "failed")
                and _SAFE_CODE_RE.fullmatch(stripped)
                and lowered not in seen_lower
            ):
                seen_lower.add(lowered)
                parts.append(lowered)
    param = error.get("param")
    if isinstance(param, str) and _SAFE_PARAM_RE.fullmatch(param.strip()):
        parts.append("字段 " + param.strip())
    raw_message = error.get("message")
    if isinstance(raw_message, str):
        summary = sanitize_error_message(raw_message, max_chars=max_message_chars)
        if summary and summary.lower() not in seen_lower:
            parts.append(summary)
    return "；".join(parts)


FIELDS = (
    "resource_type",
    "source_path",
    "has_url",
    "final_source",
    "failure_reason",
    "bot_id",
    "action",
    "scope_key",
    "request_kind",
    "attempt",
    "retry",
    "max_retries",
    "delay_seconds",
    "http_status",
    "error_type",
    "error_class",
    "provider",
    "model",
    "tool",
    "status",
    "duration_ms",
    "subagent_id",
)


class DiagnosticFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data: dict[str, object] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for name in FIELDS:
            if hasattr(record, name):
                data[name] = getattr(record, name)
        if record.exc_info and record.exc_info[0]:
            data["error_type"] = record.exc_info[0].__name__
            data["frames"] = [
                {"file": Path(frame.filename).name, "line": frame.lineno, "function": frame.name}
                for frame in traceback.extract_tb(record.exc_info[2])
            ]
        return json.dumps(data, ensure_ascii=False, default=str)


def configure_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(DiagnosticFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
