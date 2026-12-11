"""Port of src/lib/api/__tests__/file-response.test.ts (7).

The streamed body is an async generator handed to StreamingResponse; "the client" is the ASGI server pulling it, so
the tests pull it by hand and close it as the server does when the client goes away.
"""

import unicodedata
from collections.abc import AsyncIterator
from urllib.parse import quote

import pytest
from api.common.file_response import StreamedBodyHooks, file_response, streamed_body

pytestmark = pytest.mark.asyncio


class TestFileResponse:
  async def test_answers_200_with_the_type_and_an_rfc_6266_attachment_header(self) -> None:
    res = file_response("hej", filename="rapport.csv", content_type="text/csv; charset=utf-8")

    assert res.status_code == 200
    assert res.headers.get("Content-Type") == "text/csv; charset=utf-8"
    assert res.headers.get("Content-Disposition") == "attachment; filename=\"rapport.csv\"; filename*=UTF-8''rapport.csv"
    assert res.headers.get("Cache-Control") is None
    assert res.body == b"hej"

  async def test_carries_a_name_a_raw_header_could_not_above_u00ff_nfd_and_a_quote(self) -> None:
    # A raw `filename="{name}"` cannot be a Latin-1 header for the first two and breaks the quoted-string on the third.
    name = "Bal̈ansräkning – \"Acme\".pdf"
    res = file_response(bytes([1]), filename=name, content_type="application/pdf", disposition="inline")

    header = res.headers["Content-Disposition"]
    assert header.startswith('inline; filename="')
    assert f"filename*=UTF-8''{quote(unicodedata.normalize('NFC', name), safe="-_.!~*'()")}" in header

  async def test_adds_cache_control_and_further_headers_only_when_given(self) -> None:
    res = file_response(
      "x",
      filename="a.zip",
      content_type="application/zip",
      cache_control="private, no-store",
      headers={"X-Request-Id": "req-1"},
    )

    assert res.headers.get("Cache-Control") == "private, no-store"
    assert res.headers.get("X-Request-Id") == "req-1"


async def source(log: list[str], parts: list[str]) -> AsyncIterator[bytes]:
  try:
    for part in parts:
      log.append(f"read {part}")
      yield part.encode()
  finally:
    log.append("closed")


class TestStreamedBody:
  async def test_sends_every_chunk_and_reports_the_size_at_the_end(self) -> None:
    log: list[str] = []
    ended: list[int] = []
    body = streamed_body(source(log, ["ab", "cde"]), StreamedBodyHooks(on_end=ended.append))

    assert b"".join([chunk async for chunk in body]) == b"abcde"
    assert ended == [5]
    assert log[-1] == "closed"

  async def test_reads_the_source_only_as_fast_as_the_client_takes_it(self) -> None:
    log: list[str] = []
    body = streamed_body(source(log, ["a", "b", "c", "d", "e"]))

    await anext(body)
    # One chunk handed over, at most one queued behind it.
    assert len([entry for entry in log if entry.startswith("read")]) <= 2

  async def test_ends_the_source_when_the_client_goes_away(self) -> None:
    log: list[str] = []
    cancelled_at: list[int] = []
    body = streamed_body(source(log, ["a", "b", "c"]), StreamedBodyHooks(on_cancel=cancelled_at.append))

    await anext(body)
    await body.aclose()
    assert log[-1] == "closed"
    assert cancelled_at
    assert cancelled_at[0] >= 1

  async def test_errors_the_body_and_reports_it_when_the_source_fails_part_way(self) -> None:
    failure = RuntimeError("storage unavailable")
    reported: list[tuple[BaseException, int]] = []

    async def failing() -> AsyncIterator[bytes]:
      yield bytes(3)
      raise failure

    body = streamed_body(failing(), StreamedBodyHooks(on_error=lambda error, sent: reported.append((error, sent))))

    with pytest.raises(RuntimeError, match="storage unavailable"):
      _ = [chunk async for chunk in body]
    assert reported == [(failure, 3)]
