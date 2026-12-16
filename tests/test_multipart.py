"""The multipart upload parser: exactly one bounded file part, bounded fields."""
from __future__ import annotations

import asyncio
import tempfile

import pytest

from perennial_agent.responses import ResponsesError, parse_multipart_file

BOUNDARY = "boundary-123"


def build(parts) -> bytes:
    out = bytearray()
    for name, filename, content_type, data in parts:
        out += b"--" + BOUNDARY.encode() + b"\r\n"
        disposition = f'form-data; name="{name}"'
        if filename is not None:
            disposition += f'; filename="{filename}"'
        out += f"Content-Disposition: {disposition}\r\n".encode()
        if content_type:
            out += f"Content-Type: {content_type}\r\n".encode()
        out += b"\r\n" + data + b"\r\n"
    out += b"--" + BOUNDARY.encode() + b"--\r\n"
    return bytes(out)


def receiver(body: bytes, chunk: int = 1024):
    state = {"offset": 0}

    async def receive():
        piece = body[state["offset"]:state["offset"] + chunk]
        state["offset"] += len(piece)
        return {"type": "http.request", "body": piece,
                "more_body": state["offset"] < len(body)}
    return receive


@pytest.fixture
def spool(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    yield tmp_path


async def test_utf8_filename_round_trips(spool):
    name = "résumé 日本.pdf"
    body = build([("file", name, "application/pdf", b"%PDF-data"),
                  ("purpose", None, None, b"user_data")])
    path, filename, media_type, digest, size, purpose = await parse_multipart_file(
        receiver(body), f"multipart/form-data; boundary={BOUNDARY}", 1024)
    try:
        assert filename == name
        assert media_type == "application/pdf" and size == 9
        assert purpose == "user_data"
    finally:
        import os
        os.unlink(path)


async def test_extended_filename_is_preferred(spool):
    async def receive():
        return {"type": "http.request", "body": (
            b"--b\r\nContent-Disposition: form-data; name=\"file\"; "
            b"filename=\"fallback.pdf\"; filename*=UTF-8''r%C3%A9sum%C3%A9.txt\r\n"
            b"Content-Type: text/plain\r\n\r\nhello\r\n--b--\r\n"), "more_body": False}

    path, filename, _media, _digest, _size, _purpose = await parse_multipart_file(
        receive, "multipart/form-data; boundary=b", 1024)
    import os
    os.unlink(path)
    assert filename == "résumé.txt"


async def test_a_second_file_part_is_refused_and_leaves_nothing(spool):
    body = build([("file", "a.bin", "application/octet-stream", b"one"),
                  ("file", "b.bin", "application/octet-stream", b"two")])
    with pytest.raises(ResponsesError) as error:
        await parse_multipart_file(
            receiver(body), f"multipart/form-data; boundary={BOUNDARY}", 1024)
    assert error.value.code == "multiple_files"
    assert list(spool.iterdir()) == []


async def test_a_large_field_is_refused(spool):
    body = build([("file", "a.bin", "application/octet-stream", b"one"),
                  ("purpose", None, None, b"x" * 20_000)])
    with pytest.raises(ResponsesError) as error:
        await parse_multipart_file(
            receiver(body), f"multipart/form-data; boundary={BOUNDARY}", 1024)
    assert error.value.code == "invalid_field"
    assert list(spool.iterdir()) == []


async def test_a_large_header_is_refused(spool):
    body = build([("file", "x" * 20_000, "application/octet-stream", b"one")])
    with pytest.raises(ResponsesError) as error:
        await parse_multipart_file(
            receiver(body), f"multipart/form-data; boundary={BOUNDARY}", 1024)
    assert error.value.code in {"invalid_multipart", "invalid_field"}
    assert list(spool.iterdir()) == []


async def test_oversized_file_is_refused_incrementally(spool):
    body = build([("file", "a.bin", "application/octet-stream", b"x" * 5000)])
    with pytest.raises(ResponsesError) as error:
        await parse_multipart_file(
            receiver(body, chunk=256), f"multipart/form-data; boundary={BOUNDARY}", 1024)
    assert error.value.code == "file_too_large"
    assert list(spool.iterdir()) == []


async def test_cancellation_cleans_up_the_spool(spool):
    body = build([("file", "a.bin", "application/octet-stream", b"x" * 5000)])
    calls = {"count": 0}

    async def receive():
        calls["count"] += 1
        if calls["count"] > 1:
            raise asyncio.CancelledError
        return {"type": "http.request", "body": body[:120], "more_body": True}

    with pytest.raises(asyncio.CancelledError):
        await parse_multipart_file(
            receive, f"multipart/form-data; boundary={BOUNDARY}", 1024)
    assert list(spool.iterdir()) == []


@pytest.mark.parametrize("suffix", [b"", b"\r\n--boundary-123"])
async def test_missing_closing_boundary_is_rejected(spool, suffix):
    body = (b'--boundary-123\r\nContent-Disposition: form-data; name="file"; '
            b'filename="a.txt"\r\n\r\nhello' + suffix)
    with pytest.raises(ResponsesError) as error:
        await parse_multipart_file(receiver(body), f"multipart/form-data; boundary={BOUNDARY}", 1024)
    assert error.value.status == 400
    assert error.value.code == "invalid_multipart"
    assert list(spool.iterdir()) == []


async def test_cancellation_waits_for_parser_worker(spool, monkeypatch):
    import threading

    from python_multipart.multipart import MultipartParser

    entered, release = threading.Event(), threading.Event()
    original = MultipartParser.write

    def blocked(self, data):
        entered.set()
        assert release.wait(10)
        return original(self, data)

    monkeypatch.setattr(MultipartParser, "write", blocked)
    body = build([("file", "a.txt", "text/plain", b"private")])
    task = asyncio.create_task(parse_multipart_file(
        receiver(body), f"multipart/form-data; boundary={BOUNDARY}", 1024))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert list(spool.iterdir()) == []
