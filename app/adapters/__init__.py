"""Protocol adapter contracts and OpenAI-compatible implementation."""

from app.adapters.base import (
    ProtocolAdapter,
    ProtocolAdapterError,
    StreamParseResult,
    UpstreamRequest,
)
from app.adapters.openai_compat import OpenAICompatAdapter
from app.adapters.sse import (
    SSEEvent,
    SSEParseError,
    SSEParser,
    format_sse_data,
    format_sse_done,
)

__all__ = [
    "OpenAICompatAdapter",
    "ProtocolAdapter",
    "ProtocolAdapterError",
    "SSEEvent",
    "SSEParseError",
    "SSEParser",
    "StreamParseResult",
    "UpstreamRequest",
    "format_sse_data",
    "format_sse_done",
]
