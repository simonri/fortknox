"""The files of an archive and how they are held until the ZIP writer reaches them (port of src/lib/reports/archive-folder.ts)."""

import asyncio
import zlib
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from api.common.js_json import js_key_order, js_string, js_stringify
from api.reports.zip_writer import ZipEntry, ZipPart, write_zip

type ArchiveContent = str | bytes | Sequence[ZipPart]
"""What a file in the archive holds: text (written as UTF-8), bytes, or bytes in parts written in order."""

type ArchiveRead = Callable[[], Awaitable[ArchiveContent | None]]
"""A file read when the writer reaches it rather than when it is added, which is how the underlag go in: memory then holds the files
being written, not all of them. None leaves the file out (a failed read, which the archive's manifest records)."""


def js_stringify_pretty(value: Any, indent: str = "") -> str:
  """JSON.stringify(value, null, 2) of a value in js_stringify's terms (to_js_value first for anything else)."""
  inner = indent + "  "
  if isinstance(value, Mapping) and value:
    fields = {str(k): v for k, v in value.items()}
    body = ",\n".join(f"{inner}{js_string(k)}: {js_stringify_pretty(fields[k], inner)}" for k in js_key_order(fields))
    return f"{{\n{body}\n{indent}}}"
  if isinstance(value, list | tuple) and value:
    body = ",\n".join(inner + js_stringify_pretty(v, inner) for v in value)
    return f"[\n{body}\n{indent}]"
  return js_stringify(value)


def json_array_element(value: Any) -> bytes:
  """jsonArrayElement: one element of the array's JSON.stringify(array, null, 2) as UTF-8. With json_array it writes a long array as
  the same bytes while neither its objects nor its text are held whole."""
  return f"  {js_stringify_pretty(value, '  ')}".encode()


class DeflatedBytes:
  """Bytes held deflated until the ZIP writer reads them, and inflated each time it does. The archive stores them as they are: what
  changes is only what the process holds meanwhile. `dictionary` is zlib's preset dictionary, text much like the bytes."""

  __slots__ = ("_held", "dictionary", "length")

  def __init__(self, data: bytes, dictionary: bytes | None = None) -> None:
    self.length = len(data)
    self.dictionary = dictionary
    # The fastest level: the history is built inside the SIE read lease, which lasts five minutes.
    settings = (zlib.Z_BEST_SPEED, zlib.DEFLATED, -zlib.MAX_WBITS, zlib.DEF_MEM_LEVEL, zlib.Z_DEFAULT_STRATEGY)
    deflate = zlib.compressobj(*settings, zdict=dictionary) if dictionary else zlib.compressobj(*settings)
    self._held = deflate.compress(data) + deflate.flush()

  def bytes(self) -> bytes:
    inflate = zlib.decompressobj(-zlib.MAX_WBITS, zdict=self.dictionary) if self.dictionary else zlib.decompressobj(-zlib.MAX_WBITS)
    return inflate.decompress(self._held) + inflate.flush()


_DICTIONARY_BYTES = 4096
"""How much of the first element deflated_json_array_elements deflates the others against."""


def deflated_json_array_elements() -> Callable[[Any], DeflatedBytes]:
  """deflatedJsonArrayElements: json_array_element held deflated, for the elements of a long array that are put in order only once all
  have arrived. Each is deflated against the start of the first one: the rows of one behandlingshistorik share their keys and many
  values. Only the start: zlib copies the dictionary for every row."""
  dictionary: bytes | None = None

  def hold(value: Any) -> DeflatedBytes:
    nonlocal dictionary
    element = json_array_element(value)
    if dictionary is None:
      dictionary = element[:_DICTIONARY_BYTES]
    return DeflatedBytes(element, dictionary)

  return hold


_HELD_TEXT_BYTES = 1 << 20
"""About how much of an array's text one held part covers (deflated_json_array)."""


async def deflated_json_array(fill: Callable[[Callable[[Any], None]], Awaitable[None]]) -> list[ZipPart]:
  """deflatedJsonArray: JSON.stringify(array, null, 2) in parts, for an array whose elements arrive in their order: `fill` pushes each
  value. The text is held deflated about a megabyte at a time."""
  held: list[ZipPart] = []
  waiting = bytearray()
  text_bytes = count = 0

  def hold() -> None:
    nonlocal text_bytes
    held.append(DeflatedBytes(bytes(waiting)))
    waiting.clear()
    text_bytes = 0

  def push(value: Any) -> None:
    nonlocal count, text_bytes
    element = json_array_element(value)
    waiting.extend(b"[\n" if count == 0 else b",\n")
    waiting.extend(element)
    count += 1
    text_bytes += len(element) + 2
    if text_bytes >= _HELD_TEXT_BYTES:
      hold()

  await fill(push)
  if count == 0:
    return [b"[]"]
  waiting.extend(b"\n]")
  hold()
  return held


def json_array(elements: Sequence[ZipPart]) -> list[ZipPart]:
  """jsonArray: JSON.stringify(array, null, 2) in parts, from the array's elements made by json_array_element."""
  if not elements:
    return [b"[]"]
  parts: list[ZipPart] = [b"[\n"]
  for element in elements:
    parts += (element, b",\n")
  parts[-1] = b"\n]"
  return parts


async def _written() -> ArchiveContent | None:
  """Stands in for a file once the writer has had it: its content is let go, and a second zip() fails instead of missing it."""
  raise RuntimeError("An archive is written once: this file was written already")


class ArchiveFolder:
  """ArchiveFolder: the files of an archive in the order they are written, addressed by folder. A path added twice keeps its first
  place and its last content."""

  __slots__ = ("_files", "_prefix")

  def __init__(self, files: dict[str, ArchiveContent | ArchiveRead] | None = None, prefix: str = "") -> None:
    self._files = {} if files is None else files
    self._prefix = prefix

  def file(self, name: str, content: ArchiveContent | ArchiveRead) -> None:
    self._files[self._prefix + name] = content

  def folder(self, name: str) -> "ArchiveFolder":
    return ArchiveFolder(self._files, f"{self._prefix}{name}/")

  def zip(self, *, date: datetime | None = None) -> AsyncIterator[bytes]:
    """The whole archive as ZIP bytes, produced as they are read: a deferred file is read when the writer reaches it. Read it once:
    deferred reads do not repeat, and each file is let go once it is written."""
    return write_zip(self._entries(), date=date)

  async def _entries(self) -> AsyncIterator[ZipEntry]:
    for name in list(self._files):
      content = self._files[name]
      self._files[name] = _written
      data = await content() if callable(content) else content
      if data is not None:
        yield ZipEntry(name, data.encode() if isinstance(data, str) else data)


def read_ahead(reads: Sequence[ArchiveRead], ahead: int) -> list[ArchiveRead]:
  """readAhead: start each read up to `ahead` places before the writer reaches it, so an archive of thousands of underlag does not
  spend its time waiting on storage round trips. At most `ahead + 1` files are held at once, and each read is let go as soon as it is
  handed over."""
  in_flight: dict[int, asyncio.Future[ArchiveContent | None]] = {}
  started = 0

  def read_at(index: int) -> ArchiveRead:
    def read() -> Awaitable[ArchiveContent | None]:
      nonlocal started
      while started < len(reads) and started <= index + ahead:
        future = asyncio.ensure_future(reads[started]())
        # Observed when its turn comes; until then a failure must not be reported as never retrieved.
        future.add_done_callback(lambda done: done.cancelled() or done.exception())
        in_flight[started] = future
        started += 1
      pending = in_flight.pop(index, None)
      return pending if pending is not None else reads[index]()

    return read

  return [read_at(index) for index in range(len(reads))]


class ArchiveTooLargeError(Exception):
  """An archive past its caller's max_bytes, raised while it is built: a caller that keeps the archive in memory learns it will not fit
  before it holds it whole."""

  def __init__(self, max_bytes: int) -> None:
    super().__init__(f"The archive is over {int(max_bytes / 1024 / 1024 + 0.5)} MB")
    self.max_bytes = max_bytes


async def collect_bytes(chunks: AsyncIterable[bytes], max_bytes: int | None = None) -> bytes:
  """collectBytes: a byte stream read to its end. With max_bytes, stops reading and raises ArchiveTooLargeError once it has passed it."""
  out = bytearray()
  async for chunk in chunks:
    out += chunk
    if max_bytes is not None and len(out) > max_bytes:
      raise ArchiveTooLargeError(max_bytes)
  return bytes(out)
