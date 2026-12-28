"""An archive's files and how they are held until they are written (port of src/lib/reports/__tests__/archive-folder.test.ts; its JSON
text against JSON.stringify's is in tests/parity/reports/test_parity_archive.py). Bytes are immutable here, so the cases about a
reader that detaches a buffer it was handed keep only what is written."""

import asyncio
import io
import json
import zipfile
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest
from api.reports.archive_folder import (
  ArchiveContent,
  ArchiveFolder,
  ArchiveRead,
  ArchiveTooLargeError,
  DeflatedBytes,
  collect_bytes,
  deflated_json_array,
  deflated_json_array_elements,
  js_stringify_pretty,
  json_array,
  json_array_element,
  read_ahead,
)
from api.reports.zip_writer import ZipPart, part_bytes


def text_of(parts: Sequence[ZipPart]) -> str:
  return b"".join(map(part_bytes, parts)).decode()


def reading(content: ArchiveContent | None) -> ArchiveRead:
  async def read() -> ArchiveContent | None:
    return content

  return read


async def held(values: Sequence[Any]) -> list[ZipPart]:
  async def fill(push: Any) -> None:
    for value in values:
      push(value)

  return await deflated_json_array(fill)


AWKWARD_ROW: dict[str, Any] = {
  "id": "a-1",
  "company_id": None,
  "old_state": {"amount": -12.5, "list": [1, "två", None, True, {"deep": []}], "empty": {}},
  "new_state": {"text": 'rad\nbrytning "citat" \\ € 🧾 \u2028 åäö'},
  "created_at": "2026-11-20T04:00:00.000Z",
}
AWKWARD_ARRAYS: list[list[Any]] = [[AWKWARD_ROW, None, 0, "text", [], {}, [[1, [2]], {"a": []}]], [AWKWARD_ROW], []]

# A history of rows like the audit log's, past one held part (1 MB) of text.
LONG_HISTORY = [{**AWKWARD_ROW, "id": f"audit-{i}", "new_state": {**AWKWARD_ROW["new_state"], "note": f"rad {i} {'åäö x ' * (i % 97)}"}} for i in range(1500)]


class TestArchiveFolder:
  @pytest.mark.asyncio
  async def test_writes_files_in_the_order_added_and_leaves_out_a_read_that_returns_none(self) -> None:
    root = ArchiveFolder()
    root.file("LÄSMIG.txt", "hej")
    dokument = root.folder("dokument")
    dokument.file("a.pdf", reading(b"\x01\x02\x03"))
    dokument.file("saknas.pdf", reading(None))
    dokument.folder("2024").file("b.pdf", b"\x04")
    root.file("LÄSMIG.txt", "hej igen")  # keeps its place, takes the new content

    archive = zipfile.ZipFile(io.BytesIO(await collect_bytes(root.zip())))
    assert archive.namelist() == ["LÄSMIG.txt", "dokument/a.pdf", "dokument/2024/b.pdf"]
    assert archive.read("LÄSMIG.txt") == b"hej igen"
    assert archive.read("dokument/a.pdf") == b"\x01\x02\x03"

  @pytest.mark.asyncio
  async def test_is_written_once(self) -> None:
    root = ArchiveFolder()
    root.file("a.txt", "a")
    await collect_bytes(root.zip())
    with pytest.raises(RuntimeError, match="written once"):
      await collect_bytes(root.zip())

  @pytest.mark.asyncio
  async def test_reads_a_deferred_file_only_when_the_writer_reaches_it(self) -> None:
    root = ArchiveFolder()
    read: list[str] = []

    def deferred(name: str) -> ArchiveRead:
      async def content() -> ArchiveContent:
        read.append(name)
        return name

      return content

    for name in "abc":
      root.file(name, deferred(name))
    archive = root.zip()
    await anext(archive)
    assert read == ["a"]
    await anext(archive)  # a's data
    await anext(archive)  # b's header
    assert read == ["a", "b"]


class TestJsonArray:
  def test_writes_the_text_of_the_array_one_element_at_a_time(self) -> None:
    for array in AWKWARD_ARRAYS:
      assert text_of(json_array([json_array_element(value) for value in array])) == js_stringify_pretty(array)
    assert json.loads(js_stringify_pretty(AWKWARD_ARRAYS)) == AWKWARD_ARRAYS

  @pytest.mark.asyncio
  async def test_two_arrays_written_one_after_the_other_keep_their_separators(self) -> None:
    root = ArchiveFolder()
    root.file("a.json", json_array([json_array_element(n) for n in (1, 2, 3)]))
    root.file("b.json", json_array([json_array_element(4)]))
    archive = zipfile.ZipFile(io.BytesIO(await collect_bytes(root.zip())))
    assert (archive.read("a.json"), archive.read("b.json")) == (b"[\n  1,\n  2,\n  3\n]", b"[\n  4\n]")


class TestDeflatedBytes:
  def test_reads_back_its_bytes_each_time(self) -> None:
    data = js_stringify_pretty(LONG_HISTORY[:50]).encode()
    for dictionary in (None, data[:4000]):
      deflated = DeflatedBytes(data, dictionary)
      assert deflated.length == len(data)
      assert deflated.bytes() == data
      assert deflated.bytes() == data
      assert len(deflated._held) < len(data) / 4


class TestDeflatedJsonArrays:
  @pytest.mark.asyncio
  async def test_write_the_text_of_the_array(self) -> None:
    for array in (*AWKWARD_ARRAYS, LONG_HISTORY):
      assert text_of(await held(array)) == js_stringify_pretty(array)
      hold = deflated_json_array_elements()
      assert text_of(json_array([hold(value) for value in array])) == js_stringify_pretty(array)

  def test_deflate_each_element_against_the_start_of_the_first_one_only(self) -> None:
    # A first row of hundreds of KB (an audited annual report): zlib copies the dictionary on every row.
    first = {"table_name": "annual_report_versions", "new_state": {"report_data": "årsredovisning " * 40_000}}
    hold = deflated_json_array_elements()
    elements = [hold(first), hold(AWKWARD_ROW)]
    assert [len(element.dictionary or b"") for element in elements] == [4096, 4096]
    assert text_of(json_array(elements)) == js_stringify_pretty([first, AWKWARD_ROW])

  @pytest.mark.asyncio
  async def test_hold_a_long_array_in_parts_of_about_a_megabyte(self) -> None:
    parts = await held(LONG_HISTORY)
    assert len(js_stringify_pretty(LONG_HISTORY).encode()) > 1 << 20
    assert len(parts) > 1
    assert all(isinstance(part, DeflatedBytes) for part in parts)
    # Every part but the last holds a megabyte of text and at most one element more.
    for part in parts[:-1]:
      assert 1 << 20 <= len(part_bytes(part)) < (1 << 20) + 16 * 1024

  @pytest.mark.asyncio
  async def test_write_a_long_array_through_the_zip_writer_as_the_same_file(self) -> None:
    folder = ArchiveFolder()
    folder.file("all.json", await held(LONG_HISTORY))
    hold = deflated_json_array_elements()
    folder.file("period.json", json_array([hold(value) for value in LONG_HISTORY]))
    archive = zipfile.ZipFile(io.BytesIO(await collect_bytes(folder.zip())))
    expected = js_stringify_pretty(LONG_HISTORY).encode()
    assert archive.read("all.json") == expected
    assert archive.read("period.json") == expected


class TestReadAhead:
  @pytest.mark.asyncio
  async def test_keeps_at_most_ahead_reads_in_flight_beyond_the_one_being_written(self) -> None:
    pending = [asyncio.Future[str]() for _ in range(6)]
    started: list[int] = []

    def read_of(i: int) -> ArchiveRead:
      async def read() -> ArchiveContent:
        started.append(i)
        return await pending[i]

      return read

    reads = read_ahead([read_of(i) for i in range(6)], 2)
    first = reads[0]()
    await asyncio.sleep(0)
    assert started == [0, 1, 2]
    pending[0].set_result("0")
    assert await first == "0"

    second = reads[1]()
    await asyncio.sleep(0)
    assert started == [0, 1, 2, 3]
    pending[1].set_result("1")
    assert await second == "1"
    pending[2].set_result("2")
    pending[3].set_result("3")

  @pytest.mark.asyncio
  async def test_hands_each_read_its_own_result_in_order_whatever_order_they_finish_in(self) -> None:
    pending = [asyncio.Future[str]() for _ in range(3)]

    def read_of(i: int) -> ArchiveRead:
      async def read() -> ArchiveContent:
        return await pending[i]

      return read

    reads = read_ahead([read_of(i) for i in range(3)], 5)
    results = [reads[i]() for i in range(3)]
    for i, value in ((2, "c"), (0, "a"), (1, "b")):
      pending[i].set_result(value)
    assert [await result for result in results] == ["a", "b", "c"]

  @pytest.mark.asyncio
  async def test_does_not_report_a_read_that_fails_ahead_of_its_turn_and_raises_it_there(self) -> None:
    async def fails() -> ArchiveContent:
      raise ConnectionError("storage unavailable")

    reads = read_ahead([reading("a"), fails], 1)
    assert await reads[0]() == "a"
    await asyncio.sleep(0)
    with pytest.raises(ConnectionError, match="storage unavailable"):
      await reads[1]()


class TestCollectBytesWithMaxBytes:
  @pytest.mark.asyncio
  async def test_collects_a_stream_up_to_and_at_the_cap(self) -> None:
    async def chunks() -> AsyncIterator[bytes]:
      yield bytes(3)
      yield bytes(4)

    assert len(await collect_bytes(chunks(), 7)) == 7

  @pytest.mark.asyncio
  async def test_stops_at_the_first_chunk_past_the_cap_without_reading_on(self) -> None:
    read = 0

    async def counted() -> AsyncIterator[bytes]:
      nonlocal read
      for _ in range(3):
        read += 1
        yield bytes(4)

    with pytest.raises(ArchiveTooLargeError):
      await collect_bytes(counted(), 6)
    assert read == 2
