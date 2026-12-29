"""Cutting a file into upload requests as it is read (port of src/extensions/general/cloud-backup/lib/upload-chunks.ts,
ported early by import_export.api.05 part 2)."""

from collections.abc import AsyncGenerator, AsyncIterable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class UploadChunk:
  data: bytes
  last: bool
  """No byte of the file comes after this chunk."""


async def upload_chunks(source: AsyncIterable[bytes], size: int) -> AsyncGenerator[UploadChunk]:
  """uploadChunks: chunks of exactly `size` bytes, the last one shorter (or empty, for an empty stream) and marked, as both
  upload protocols say so on the request that ends the file. A full chunk is handed on only once the next byte has
  arrived, so memory holds at most two chunks besides the piece of the source being cut. The source is closed when the
  upload ends early."""
  filling = bytearray()
  full: bytes | None = None
  try:
    async for part in source:
      view = memoryview(part)
      at = 0
      while at < len(view):
        if full is not None:
          yield UploadChunk(full, last=False)
          full = None
        take = min(size - len(filling), len(view) - at)
        filling += view[at : at + take]
        at += take
        if len(filling) == size:
          full = bytes(filling)
          filling = bytearray()
    yield UploadChunk(bytes(filling) if full is None else full, last=True)
  finally:
    if isinstance(source, AsyncGenerator):
      await source.aclose()
