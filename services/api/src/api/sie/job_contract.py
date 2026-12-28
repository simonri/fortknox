"""The contract of the durable SIE import job: its limits, states and payload identity (port of
src/lib/import/sie-job-contract.ts). A job, its manifest and its entries are dicts under the TS's keys, the ones the
database functions read out of the stored JSON."""

import hashlib
import time
import unicodedata
from collections.abc import Iterable, Iterator, Mapping
from typing import Any, Final, Literal, TypedDict

from api.common.js_json import js_stringify, to_js_value

SIE_JOB_VERSION: Final = 1

FILE_BYTES: Final = 50 * 1024 * 1024
# A year's vouchers in one file: they take source ordinals 0 to 149 999 and no more. An undo receipt is numbered by the
# lowest ordinal it reverses, and the name and VAT restore receipts start at 150 000 (sie_final_ordinals).
FILE_VOUCHERS: Final = 150_000
CHUNK_VOUCHERS: Final = 200
CHUNK_LINES: Final = 2_000
CHUNK_BYTES: Final = 1024 * 1024

type SIEJobState = Literal["queued", "preparing", "running", "reconciling", "paused", "finalizing", "completed", "undoing", "undone", "failed"]
type SIEJobPhase = Literal["prepare", "vouchers", "finalize", "undo"]


class SIEFinalOrdinals(TypedDict):
  """The source ordinals of the two entries a job writes after the file's vouchers."""

  openingBalance: int
  adjustment: int


_LEGACY_LAST_VOUCHER: Final = 50_000


def sie_final_ordinals(past_last_voucher: int) -> SIEFinalOrdinals:
  """Where a job puts its IB and its migration adjustment, given the first source ordinal past the file's vouchers.

  Up to the old limit of 50 000 vouchers they keep 50 000 and 50 001, as every earlier job used, so a job prepared
  across that change saves the same final chunk again. A larger file would collide with them, so it uses 1 000 000 and
  1 000 001: past every voucher, and clear of the undo receipts at 150 000 to 179 999. The job seals the pair in its
  manifest, where complete_sie_import_job reads it."""
  if past_last_voucher <= _LEGACY_LAST_VOUCHER:
    return {"openingBalance": 50_000, "adjustment": 50_001}
  return {"openingBalance": 1_000_000, "adjustment": 1_000_001}


def sealed_sie_final_ordinals(manifest: Mapping[str, Any]) -> SIEFinalOrdinals:
  """The pair a prepared job sealed; one sealed before the manifest carried it used 50 000 and 50 001."""
  sealed = manifest.get("finalOrdinals") or {}
  opening, adjustment = sealed.get("openingBalance"), sealed.get("adjustment")
  if type(opening) is int and type(adjustment) is int:
    return {"openingBalance": opening, "adjustment": adjustment}
  return sie_final_ordinals(0)


def is_sie_job_unresolved(state: str) -> bool:
  return state not in ("completed", "undone", "failed")


def _locale_key(key: str) -> tuple[str, str, str]:
  """localeCompare('en') for the payloads' keys: letters without accent or case first, then accents, then lower case
  before upper."""
  decomposed = unicodedata.normalize("NFD", key)
  base = "".join(c for c in decomposed if not unicodedata.combining(c))
  return base.casefold(), decomposed.casefold(), key.swapcase()


def _canonical(value: Any) -> Any:
  if isinstance(value, dict):
    return {key: _canonical(value[key]) for key in sorted(value, key=_locale_key)}
  if isinstance(value, list):
    return [_canonical(item) for item in value]
  return value


def canonical_json(value: Any) -> str:
  """canonicalJSON: identity is independent of the order of object keys, never of array order."""
  return js_stringify(_canonical(to_js_value(value)))


def hash_sie_payload(value: Any) -> str:
  return hashlib.sha256(canonical_json(value).encode("utf-8", "replace")).hexdigest()


def json_bytes(value: Any) -> int:
  """Buffer.byteLength(JSON.stringify(value), 'utf8')."""
  return len(js_stringify(to_js_value(value)).encode("utf-8", "replace"))


def exceeds_sie_entry_limits(entry: Mapping[str, Any], entry_bytes: int | None = None) -> bool:
  """One entry is larger than a chunk may carry (2 000 lines or 1 MB with the array brackets): chunk_sie_entries refuses
  it, failing the whole job."""
  size = json_bytes(entry) if entry_bytes is None else entry_bytes
  return len(entry["lines"]) > CHUNK_LINES or size + 2 > CHUNK_BYTES


def chunk_sie_entries[T: Mapping[str, Any]](entries: Iterable[T]) -> Iterator[list[T]]:
  """Whole entries in chunks within the voucher, line and UTF-8 byte limits, brackets and separators counted."""
  chunk: list[T] = []
  size, lines = 2, 0
  for entry in entries:
    entry_bytes = json_bytes(entry)
    if exceeds_sie_entry_limits(entry, entry_bytes):
      raise ValueError(f"SIE-verifikation {entry['sourceId']} överskrider gränsen på 2 000 rader eller 1 MB.")
    separator = 1 if chunk else 0
    if chunk and (len(chunk) >= CHUNK_VOUCHERS or lines + len(entry["lines"]) > CHUNK_LINES or size + separator + entry_bytes > CHUNK_BYTES):
      yield chunk
      chunk, size, lines = [], 2, 0
    size += (1 if chunk else 0) + entry_bytes
    lines += len(entry["lines"])
    chunk.append(entry)
  if chunk:
    yield chunk


def resumed_sie_state(phase: SIEJobPhase, done: int, total: int) -> SIEJobState:
  """A lost response preserves the phase, including a partially completed undo."""
  if phase == "undo":
    return "undoing"
  if phase == "prepare":
    return "preparing"
  if phase == "finalize" or done == total:
    return "finalizing"
  return "running"


def sie_retry_delay_seconds(failures: int) -> int:
  return min(15 * 2 ** min(max(failures - 1, 0), 8), 3600)


def now_ms() -> float:
  """Date.now(): the clock the job's deadlines are read against."""
  return time.time() * 1000
