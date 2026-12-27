"""A ZIP writer that streams (port of src/lib/reports/zip-writer.ts): entries go in one at a time and the archive's bytes come out as
each entry is written, so memory holds one entry rather than the whole archive.

Entries are stored, not deflated: the receipts and PDFs that make up the bulk are compressed already. Each entry's bytes are in
hand before its header is written, so the header carries the real CRC and sizes and no data descriptor is needed.

ZIP64 records (APPNOTE.TXT 4.5) are written only once an offset or the central directory passes 4 GiB, or the entries pass 65,535;
below that the output is a plain ZIP that every unzipper reads.
"""

import struct
import zlib
from collections.abc import AsyncIterable, AsyncIterator, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol


class ZipPartSource(Protocol):
  """A part whose bytes are made when the writer reads it. Every part is read twice, for the entry's CRC and size and to write it,
  and each read must give the same `length` bytes."""

  @property
  def length(self) -> int: ...

  def bytes(self) -> bytes: ...


type ZipPart = bytes | ZipPartSource


@dataclass(frozen=True, slots=True)
class ZipEntry:
  name: str
  """Path inside the archive, '/'-separated."""
  data: bytes | Sequence[ZipPart]
  """The bytes, whole or in parts written one after another."""


_UINT16_MARKER = 0xFFFF
_UINT32_MARKER = 0xFFFFFFFF
# DOS platform, the version JSZip stamped on Accounted's archives before this writer.
_MADE_BY = 0x0014
_NEEDED_STORED = 10
_NEEDED_ZIP64 = 45
# General purpose bit 11: the name is UTF-8.
_FLAG_UTF8 = 0x0800


@dataclass(frozen=True, slots=True)
class Zip64From:
  """The values at which a 32-bit and a 16-bit field switch to ZIP64. Only tests lower them."""

  uint32: int = _UINT32_MARKER
  uint16: int = _UINT16_MARKER


def crc32(data: bytes, previous: int = 0) -> int:
  """CRC-32 (ISO-HDLC); `previous` is the checksum of the data before `data`, for data that arrives in parts."""
  return zlib.crc32(data, previous)


def part_bytes(part: ZipPart) -> bytes:
  return part if isinstance(part, bytes) else part.bytes()


def _dos_date_time(date: datetime) -> tuple[int, int]:
  """DOS time and day in UTC."""
  utc = date.astimezone(UTC)
  return (utc.hour << 11) | (utc.minute << 5) | utc.second // 2, ((utc.year - 1980) << 9) | (utc.month << 5) | utc.day


def _unicode_path_field(name: bytes) -> bytes:
  """The Info-ZIP Unicode Path field (0x7075) for a name outside ASCII: Info-ZIP unzip wants an extra field before it trusts the
  UTF-8 flag."""
  return struct.pack("<HHBI", 0x7075, 5 + len(name), 1, crc32(name)) + name


def _zip64_offset_field(offset: int) -> bytes:
  """ZIP64 extended information in a central header: only the local header offset overflows."""
  return struct.pack("<HHQ", 0x0001, 8, offset)


async def _iterate(entries: AsyncIterable[ZipEntry] | Iterable[ZipEntry]) -> AsyncIterator[ZipEntry]:
  if isinstance(entries, AsyncIterable):
    async for entry in entries:
      yield entry
  else:
    for entry in entries:
      yield entry


async def write_zip(
  entries: AsyncIterable[ZipEntry] | Iterable[ZipEntry], *, date: datetime | None = None, zip64_from: Zip64From | None = None
) -> AsyncIterator[bytes]:
  """writeZip: the entries as a ZIP, its bytes in order. The next entry is not pulled until the current one has been handed on, so a
  lazy source reads one file at a time."""
  time, day = _dos_date_time(date or datetime.now(UTC))
  limits = zip64_from or Zip64From()
  central: list[bytes] = []
  offset = 0

  async for entry in _iterate(entries):
    parts = [entry.data] if isinstance(entry.data, bytes) else entry.data
    size = crc = 0
    for part in parts:
      data = part_bytes(part)
      size += len(data)
      crc = crc32(data, crc)
    # An entry this large needs ZIP64 sizes in its headers, which this writer does not write: refused rather than wrapped.
    if size >= _UINT32_MARKER:
      raise ValueError(f"ZIP entry too large: {entry.name}")
    name = entry.name.encode()
    is_utf8 = not entry.name.isascii()
    extra = _unicode_path_field(name) if is_utf8 else b""
    flags = _FLAG_UTF8 if is_utf8 else 0

    local = struct.pack("<IHHHHHIIIHH", 0x04034B50, _NEEDED_STORED, flags, 0, time, day, crc, size, size, len(name), len(extra)) + name + extra
    yield local
    written = 0
    for part in parts:
      data = part_bytes(part)
      written += len(data)
      if data:
        yield data
    # A part that read back other bytes would leave the header's size and every later offset wrong.
    if written != size:
      raise ValueError(f"ZIP entry changed while it was written: {entry.name}")

    zip64 = offset >= limits.uint32
    central_extra = extra + _zip64_offset_field(offset) if zip64 else extra
    central.append(
      struct.pack(
        "<IHHHHHHIIIHHHHHII",
        0x02014B50,
        (_MADE_BY & 0xFF00) | _NEEDED_ZIP64 if zip64 else _MADE_BY,
        _NEEDED_ZIP64 if zip64 else _NEEDED_STORED,
        flags,
        0,
        time,
        day,
        crc,
        size,
        size,
        len(name),
        len(central_extra),
        0,
        0,
        0,
        0,
        _UINT32_MARKER if zip64 else offset,
      )
      + name
      + central_extra
    )
    offset += len(local) + size

  directory = b"".join(central)
  count = len(central)
  yield directory

  count_overflows = count >= limits.uint16
  size_overflows = len(directory) >= limits.uint32
  offset_overflows = offset >= limits.uint32
  if count_overflows or size_overflows or offset_overflows:
    # 44: the size of the rest of this record.
    yield struct.pack("<IQHHIIQQQQ", 0x06064B50, 44, _NEEDED_ZIP64, _NEEDED_ZIP64, 0, 0, count, count, len(directory), offset)
    yield struct.pack("<IIQI", 0x07064B50, 0, offset + len(directory), 1)

  entry_count = _UINT16_MARKER if count_overflows else count
  yield struct.pack(
    "<IHHHHIIH",
    0x06054B50,
    0,
    0,
    entry_count,
    entry_count,
    _UINT32_MARKER if size_overflows else len(directory),
    _UINT32_MARKER if offset_overflows else offset,
    0,
  )
