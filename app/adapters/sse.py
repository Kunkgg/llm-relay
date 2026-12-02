from __future__ import annotations

import codecs
import json
from dataclasses import dataclass
from typing import Any


class SSEParseError(Exception):
    """Raised when an upstream SSE byte stream is malformed (e.g. invalid UTF-8)."""


@dataclass(frozen=True, slots=True)
class SSEEvent:
    """Single parsed Server-Sent Event."""

    data: str
    event: str | None = None
    event_id: str | None = None


class SSEParser:
    """Incremental, chunk-safe W3C Server-Sent Events parser.

    Handles:
    - arbitrary chunk boundaries (including mid-UTF-8 sequences and split CRLF)
    - LF, CRLF, and CR line endings
    - multi-line `data:` fields joined with `\\n`
    - comment lines starting with `:`
    - `event:` and `id:` fields
    - trailing EOF without a final blank line
    - strict UTF-8 validation (raises SSEParseError instead of silently corrupting)
    """

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
        self._line_buf: list[str] = []
        self._pending_cr = False
        self._data_lines: list[str] = []
        self._event_type: str | None = None
        self._event_id: str | None = None

    def feed(self, chunk: bytes) -> list[SSEEvent]:
        if not chunk:
            return []
        try:
            text = self._decoder.decode(chunk, final=False)
        except UnicodeDecodeError as exc:
            raise SSEParseError("Upstream SSE stream contained invalid UTF-8 bytes.") from exc
        return self._process_text(text)

    def finish(self) -> list[SSEEvent]:
        try:
            tail = self._decoder.decode(b"", final=True)
        except UnicodeDecodeError as exc:
            raise SSEParseError(
                "Upstream SSE stream ended with incomplete UTF-8 sequence."
            ) from exc
        events = self._process_text(tail)
        if self._line_buf:
            line = "".join(self._line_buf)
            self._line_buf.clear()
            self._process_line(line, events)
        flushed = self._flush_event()
        if flushed is not None:
            events.append(flushed)
        return events

    def _process_text(self, text: str) -> list[SSEEvent]:
        events: list[SSEEvent] = []
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if self._pending_cr:
                self._pending_cr = False
                if ch == "\n":
                    i += 1
                    continue
            if ch == "\r":
                line = "".join(self._line_buf)
                self._line_buf.clear()
                self._process_line(line, events)
                if i + 1 < n and text[i + 1] == "\n":
                    i += 2
                else:
                    self._pending_cr = True
                    i += 1
            elif ch == "\n":
                line = "".join(self._line_buf)
                self._line_buf.clear()
                self._process_line(line, events)
                i += 1
            else:
                self._line_buf.append(ch)
                i += 1
        return events

    def _process_line(self, line: str, events: list[SSEEvent]) -> None:
        if line == "":
            flushed = self._flush_event()
            if flushed is not None:
                events.append(flushed)
            return

        if line.startswith(":"):
            return

        if ":" in line:
            field_name, field_value = line.split(":", 1)
            if field_value.startswith(" "):
                field_value = field_value[1:]
        else:
            field_name, field_value = line, ""

        if field_name == "data":
            self._data_lines.append(field_value)
        elif field_name == "event":
            self._event_type = field_value or None
        elif field_name == "id" and "\x00" not in field_value:
            self._event_id = field_value or None
        # `retry` and unknown fields are ignored per SSE spec.

    def _flush_event(self) -> SSEEvent | None:
        if not self._data_lines:
            self._event_type = None
            self._event_id = None
            return None
        event = SSEEvent(
            data="\n".join(self._data_lines),
            event=self._event_type,
            event_id=self._event_id,
        )
        self._data_lines.clear()
        self._event_type = None
        self._event_id = None
        return event


def format_sse_data(payload: dict[str, Any]) -> str:
    """Serialize a JSON object as a single SSE data frame."""
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"data: {encoded}\n\n"


def format_sse_done() -> str:
    """Serialize the OpenAI SSE terminal marker."""
    return "data: [DONE]\n\n"
