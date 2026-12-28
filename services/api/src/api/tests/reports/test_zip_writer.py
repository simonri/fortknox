"""The streaming ZIP writer (port of src/lib/reports/__tests__/zip-writer.test.ts; its bytes against Node's are in
tests/parity/reports/test_parity_archive.py)."""

import io
import struct
import zipfile
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from api.reports.archive_folder import collect_bytes
from api.reports.zip_writer import Zip64From, ZipEntry, crc32, write_zip

ENTRIES = [
  ZipEntry("LÄSMIG.txt", "Räkenskapsår 2024: åäö".encode()),
  ZipEntry("sie/2024.se", b"#FLAGGA 0\n"),
  ZipEntry("dokument/2024/A17_kvitto.pdf", bytes(n * 31 % 256 for n in range(4096))),
  ZipEntry("dokument/manifest.json", b""),
]
BYTES = {entry.name: entry.data for entry in ENTRIES}


def read_back(data: bytes) -> dict[str, bytes]:
  """Every file, in order; zipfile checks each checksum as it reads."""
  with zipfile.ZipFile(io.BytesIO(data)) as archive:
    return {name: archive.read(name) for name in archive.namelist()}


class Part:
  """A part made when it is read: each read answers the next of `reads`, the last one again after that."""

  def __init__(self, *reads: bytes) -> None:
    self.reads = reads
    self.count = 0

  @property
  def length(self) -> int:
    return len(self.reads[0])

  def bytes(self) -> bytes:
    self.count += 1
    return self.reads[min(self.count, len(self.reads)) - 1]


class TestCrc32:
  def test_matches_the_standard_check_value(self) -> None:
    assert (crc32(b"123456789"), crc32(b"")) == (0xCBF43926, 0)

  def test_continues_over_data_that_arrives_in_parts(self) -> None:
    assert crc32(b"6789", crc32(b"12345")) == 0xCBF43926
    assert crc32(b"", 0xCBF43926) == 0xCBF43926


class TestWriteZip:
  @pytest.mark.asyncio
  async def test_reads_back_byte_for_byte_names_with_a_ring_and_umlauts_included(self) -> None:
    files = read_back(await collect_bytes(write_zip(ENTRIES)))
    assert list(files) == [entry.name for entry in ENTRIES]
    assert files == BYTES

  @pytest.mark.asyncio
  async def test_stamps_the_utf_8_flag_only_on_names_outside_ascii(self) -> None:
    data = await collect_bytes(write_zip(ENTRIES[:2]))
    signature, flags = struct.unpack_from("<I2xH", data, 0)
    assert (signature, flags & 0x0800) == (0x04034B50, 0x0800)  # LÄSMIG.txt
    size, name, extra = struct.unpack_from("<I4xHH", data, 18)
    signature, flags = struct.unpack_from("<I2xH", data, 30 + name + extra + size)
    assert (signature, flags & 0x0800) == (0x04034B50, 0)  # sie/2024.se

  @pytest.mark.asyncio
  async def test_pulls_the_next_entry_only_after_the_current_one_is_handed_on(self) -> None:
    pulled: list[str] = []

    async def source() -> AsyncIterator[ZipEntry]:
      for entry in ENTRIES:
        pulled.append(entry.name)
        yield entry

    writer = write_zip(source())
    await anext(writer)  # local header of the first entry
    await anext(writer)  # its data
    assert pulled == ["LÄSMIG.txt"]
    await anext(writer)
    assert pulled == ["LÄSMIG.txt", "sie/2024.se"]

  @pytest.mark.asyncio
  async def test_writes_an_entry_given_in_parts_as_the_same_bytes_as_the_entry_whole(self) -> None:
    date = datetime(2026, 11, 22, 4, tzinfo=UTC)
    whole = f'[\n  {{"text": "Faktura € mars {"å" * 3000}"}}\n]'.encode()
    parts = [whole[:2], b"", whole[2:4000], whole[4000:]]
    as_parts = await collect_bytes(write_zip([ENTRIES[0], ZipEntry("revision/b.json", parts)], date=date))
    as_whole = await collect_bytes(write_zip([ENTRIES[0], ZipEntry("revision/b.json", whole)], date=date))
    assert as_parts == as_whole
    assert read_back(as_parts)["revision/b.json"] == whole

  @pytest.mark.asyncio
  async def test_reads_a_part_twice_for_the_crc_and_to_write_it_and_writes_the_same_bytes(self) -> None:
    date = datetime(2026, 11, 23, 4, tzinfo=UTC)
    whole = f'[\n  {{"text": "Faktura € mars {"å" * 3000}"}}\n]'.encode()
    rest = Part(whole[2:])
    as_source = await collect_bytes(write_zip([ZipEntry("revision/b.json", [whole[:2], rest])], date=date))
    assert as_source == await collect_bytes(write_zip([ZipEntry("revision/b.json", whole)], date=date))
    assert rest.count == 2

  @pytest.mark.asyncio
  async def test_fails_an_entry_whose_part_reads_back_other_bytes(self) -> None:
    with pytest.raises(ValueError, match="changed while it was written"):
      await collect_bytes(write_zip([ZipEntry("x.json", [Part(b"abcd", b"abc")])]))

  @pytest.mark.asyncio
  async def test_writes_no_zip64_records_while_offsets_and_counts_fit(self) -> None:
    data = await collect_bytes(write_zip(ENTRIES))
    signature, count = struct.unpack_from("<I6xH", data, len(data) - 22)
    assert (signature, count) == (0x06054B50, len(ENTRIES))
    # No ZIP64 locator in front of the end record.
    assert struct.unpack_from("<I", data, len(data) - 42) != (0x07064B50,)

  @pytest.mark.asyncio
  async def test_switches_to_zip64_records_once_an_offset_or_the_entry_count_overflows(self) -> None:
    data = await collect_bytes(write_zip(ENTRIES, zip64_from=Zip64From(uint32=64, uint16=2)))
    end = len(data) - 22
    assert struct.unpack_from("<I6xH4xI", data, end) == (0x06054B50, 0xFFFF, 0xFFFFFFFF)
    signature, zip64_end = struct.unpack_from("<I4xQ", data, end - 20)
    assert signature == 0x07064B50
    assert struct.unpack_from("<I28xQ", data, zip64_end) == (0x06064B50, len(ENTRIES))
    # A reader that follows the ZIP64 records gets every entry back intact.
    assert read_back(data) == BYTES
