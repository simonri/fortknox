"""Port of src/extensions/general/cloud-backup/lib/__tests__/upload-chunks.test.ts."""

from collections.abc import AsyncIterator

import pytest
from api.backup.upload_chunks import upload_chunks
from api.tests.import_export.backup_wire import File

pytestmark = pytest.mark.asyncio


async def parts_of(*parts: bytes) -> AsyncIterator[bytes]:
  for part in parts:
    yield part


async def cut(source: AsyncIterator[bytes], size: int) -> list[tuple[bytes, bool]]:
  return [(chunk.data, chunk.last) async for chunk in upload_chunks(source, size)]


async def test_cuts_chunks_of_exactly_the_size_whatever_the_parts_and_marks_the_last() -> None:
  chunks = await cut(parts_of(b"\1\2", b"\3\4\5\6\7", b"", b"\x08"), 3)
  assert chunks == [(b"\1\2\3", False), (b"\4\5\6", False), (b"\7\x08", True)]


async def test_an_exact_multiple_ends_on_a_full_chunk_with_no_empty_one_after_it() -> None:
  assert await cut(parts_of(b"\1\2\3\4\5\6"), 3) == [(b"\1\2\3", False), (b"\4\5\6", True)]


async def test_a_short_stream_is_one_last_chunk_and_an_empty_one_an_empty_last_chunk() -> None:
  assert await cut(parts_of(b"\x09"), 3) == [(b"\x09", True)]
  assert await cut(parts_of(), 3) == [(b"", True)]


async def test_hands_on_a_full_chunk_only_once_the_next_byte_has_arrived() -> None:
  events: list[str] = []

  async def source() -> AsyncIterator[bytes]:
    events.append("part 1")
    yield b"\1\2\3"
    events.append("part 2")
    yield b"\4"

  async for chunk in upload_chunks(source(), 3):
    events.append(f"chunk {len(chunk.data)}{' last' if chunk.last else ''}")
  # Whether the first three bytes are the last chunk is known only from part 2.
  assert events == ["part 1", "part 2", "chunk 3", "chunk 1 last"]


async def test_copies_the_bytes_so_a_source_that_reuses_its_buffer_cannot_change_a_chunk() -> None:
  shared = bytearray(b"\1\2")

  async def source() -> AsyncIterator[bytes]:
    yield shared  # type: ignore[misc]
    shared[:] = b"\0\0"
    yield shared  # type: ignore[misc]

  assert await cut(source(), 4) == [(b"\1\2\0\0", True)]


async def test_closes_the_source_when_the_upload_ends_early() -> None:
  file = File(b"\1\2\3\4\5\6", part_size=2)
  chunks = upload_chunks(file(), 2)
  assert (await anext(chunks)).data == b"\1\2"
  await chunks.aclose()
  assert file.closed == 1
