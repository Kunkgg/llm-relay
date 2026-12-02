from __future__ import annotations

import pytest

from app.adapters.sse import SSEEvent, SSEParseError, SSEParser, format_sse_data, format_sse_done


def test_sse_parser_handles_split_chunks_crlf_utf8_comments_and_multiline_data() -> None:
    raw_stream = (
        ": keep-alive comment\r\n"
        "\r\n"
        "event: message\r\n"
        "id: evt-1\r\n"
        "data: line1\r\n"
        "data: 你好世界\r\n"
        "\r\n"
        "data: [DONE]\r\n"
        "\r\n"
    ).encode()

    # Feed 2 bytes at a time to split CRLF and multi-byte UTF-8 characters mid-codepoint
    parser = SSEParser()
    events: list[SSEEvent] = []
    for i in range(0, len(raw_stream), 2):
        events.extend(parser.feed(raw_stream[i : i + 2]))
    events.extend(parser.finish())

    assert len(events) == 2
    assert events[0] == SSEEvent(event="message", data="line1\n你好世界", event_id="evt-1")
    assert events[1] == SSEEvent(event=None, data="[DONE]", event_id=None)


def test_sse_parser_flushes_trailing_event_at_eof_without_blank_line() -> None:
    parser = SSEParser()
    events = parser.feed(b'data: {"ok": true}\n')
    assert events == []
    trailing = parser.finish()
    assert len(trailing) == 1
    assert trailing[0].data == '{"ok": true}'


def test_sse_parser_handles_split_crlf_across_chunks_without_false_blank_line() -> None:
    parser = SSEParser()
    events = []
    events.extend(parser.feed(b"data: part1\r"))
    events.extend(parser.feed(b"\ndata: part2\r\n\r\n"))
    events.extend(parser.finish())

    assert len(events) == 1
    assert events[0].data == "part1\npart2"


def test_sse_parser_raises_on_invalid_utf8_instead_of_swallowing() -> None:
    parser = SSEParser()
    with pytest.raises(SSEParseError):
        parser.feed(b"data: \xff\xfe\r\n\r\n")


def test_sse_formatting_helpers() -> None:
    assert format_sse_data({"a": 1}) == 'data: {"a":1}\n\n'
    assert format_sse_done() == "data: [DONE]\n\n"
