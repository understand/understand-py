"""Trace shared by every service that takes part in the same request journey.

It travels between services in the W3C ``traceparent`` header:
https://www.w3.org/TR/trace-context/#traceparent-header
"""

from contextvars import ContextVar
from dataclasses import dataclass
import re
import secrets
from typing import Any, Dict, Mapping, Optional, Union


TRACE_HEADER = "traceparent"

_TRACEPARENT = re.compile(r"([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})(-.*)?")
_LOOKS_LIKE_CARD = re.compile(r"[0-9]{13}")


@dataclass(frozen=True)
class TraceContext:
    trace_id: str
    # the work done by this service
    span_id: str
    # the work (usually in another service) that triggered this one
    parent_span_id: Optional[str] = None
    flags: str = "01"

    @property
    def traceparent(self) -> str:
        return f"00-{self.trace_id}-{self.span_id}-{self.flags}"


# Separate per thread and per asyncio task, so concurrent requests never mix.
_current: ContextVar[Optional[TraceContext]] = ContextVar("understand_trace", default=None)


def current_trace() -> Optional[TraceContext]:
    return _current.get()


def start_trace() -> TraceContext:
    """Start a new trace for the current request or job."""
    trace = TraceContext(trace_id=_generate_id(16), span_id=_generate_id(8))
    _current.set(trace)
    return trace


def continue_trace(source: Union[str, Mapping[Any, Any], None]) -> TraceContext:
    """Continue the caller's trace, or start a new one if there is none.

    ``source`` is the incoming request headers, a WSGI ``environ`` or a traceparent value.
    """
    match = _TRACEPARENT.fullmatch(_find_traceparent(source))
    if match is None:
        return start_trace()

    version, trace_id, parent_span_id, flags, extra = match.groups()
    # "ff" is not a valid version and version "00" has exactly 4 parts
    if version == "ff" or (version == "00" and extra) or not trace_id.strip("0") or not parent_span_id.strip("0"):
        return start_trace()

    trace = TraceContext(
        trace_id=trace_id,
        span_id=_generate_id(8),
        parent_span_id=parent_span_id,
        flags=flags,
    )
    _current.set(trace)
    return trace


def trace_headers() -> Dict[str, str]:
    """Headers to add to requests sent to your other services."""
    trace = current_trace() or start_trace()
    return {TRACE_HEADER: trace.traceparent}


def _find_traceparent(source: Any) -> str:
    if isinstance(source, str):
        return source.strip()
    if source is None:
        return ""
    try:
        for name, value in source.items():
            if _text(name).lower().replace("_", "-") in (TRACE_HEADER, "http-" + TRACE_HEADER):
                return _text(value).strip()
    except Exception:
        # tracing must never break the request being handled
        pass
    return ""


def _text(value: Any) -> str:
    return value.decode("latin-1") if isinstance(value, bytes) else str(value)


def _generate_id(size: int) -> str:
    # Understand.io masks anything that looks like a payment card number (13+ digits in
    # a row), so such ids are skipped. This also rules out the invalid all-zero id.
    while True:
        value = secrets.token_hex(size)
        if not _LOOKS_LIKE_CARD.search(value):
            return value
