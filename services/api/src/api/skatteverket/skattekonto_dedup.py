"""Dedup identity of skattekonto_transactions rows (src/lib/skatteverket/skattekonto-dedup.ts).

Two producers write the table, the API sync and the file importer of skattekontoutdrag, and both must compute byte-identical
keys or every row doubles on the next sync:

- `id:<transaktionsidentitet>` when Skatteverket's stable id is there (always on tidigare rows, sometimes on kommande);
- `h:sha256(transaktionsdatum|beloppSkatteverket|transaktionstext)` when it is not: other kommande rows and every file row.

The amount is written as JavaScript prints the number (500, not 500.00). The format is stored: never change it."""

import hashlib
from collections import defaultdict, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from api.common.js_json import js_number
from api.money import to_double


def content_signature(transaktionsdatum: str, belopp_skatteverket: int | float | Decimal, transaktionstext: str) -> str:
  """A row's content, whichever producer wrote it and whichever key it got: the hash material of the `h:` form."""
  return f"{transaktionsdatum}|{js_number(to_double(belopp_skatteverket))}|{transaktionstext}"


def compute_dedup_key(tx: Mapping[str, Any]) -> str:
  """The key of a transaction as Skatteverket's API names its fields."""
  if tx.get("transaktionsidentitet") is not None:
    return f"id:{tx['transaktionsidentitet']}"
  signature = content_signature(tx["transaktionsdatum"], tx["beloppSkatteverket"], tx["transaktionstext"])
  return _hash_key(signature)


def _hash_key(material: str) -> str:
  return f"h:{hashlib.sha256(material.encode()).hexdigest()}"


type FileRow = Mapping[str, Any]
"""A parsed statement row: transaktionsdatum, transaktionstext and belopp, positive when it is credit on the tax account."""


@dataclass(frozen=True, slots=True)
class KeyedFileRow:
  row: FileRow
  index: int
  dedup_key: str


@dataclass(frozen=True, slots=True)
class MatchedFileRow:
  row: FileRow
  index: int
  existing_id: str


@dataclass(frozen=True, slots=True)
class FilePartition:
  """`to_insert`: new, booked rows. `promotions`: upcoming rows the statement proves have settled, to be flipped to booked in place
  (their id, journal_entry_id and forfallodatum stay). `duplicates`: already there as booked rows, to be skipped."""

  to_insert: list[KeyedFileRow] = field(default_factory=list)
  promotions: list[MatchedFileRow] = field(default_factory=list)
  duplicates: list[MatchedFileRow] = field(default_factory=list)


def _file_signature(row: FileRow) -> str:
  return content_signature(row["transaktionsdatum"], row["belopp"], row["transaktionstext"])


def assign_file_dedup_keys(rows: Sequence[FileRow]) -> list[KeyedFileRow]:
  """Two equal rows in one file are legal (two payments on one day): the first gets the plain content hash, the later ones
  `|2`, `|3`, ... behind the material, so the same or an overlapping file imported again lands on the same keys."""
  seen: defaultdict[str, int] = defaultdict(int)
  keyed = []
  for index, row in enumerate(rows):
    signature = _file_signature(row)
    seen[signature] += 1
    keyed.append(KeyedFileRow(row, index, _hash_key(signature if seen[signature] == 1 else f"{signature}|{seen[signature]}")))
  return keyed


def partition_file_rows(keyed: Sequence[KeyedFileRow], existing: Sequence[Mapping[str, Any]]) -> FilePartition:
  """A file's rows against the table's (id, status, transaktionsdatum, transaktionstext, belopp_skatteverket). Matched on content,
  since the API writes `id:` keys for the transactions a file hash-keys. Each existing row is used at most once, a booked one before
  an upcoming one."""
  by_content: defaultdict[tuple[bool, str], deque[str]] = defaultdict(deque)
  for row in existing:
    signature = content_signature(row["transaktionsdatum"], row["belopp_skatteverket"], row["transaktionstext"])
    by_content[row["status"] == "booked", signature].append(row["id"])
  partition = FilePartition()
  for entry in keyed:
    signature = _file_signature(entry.row)
    if booked := by_content[True, signature]:
      partition.duplicates.append(MatchedFileRow(entry.row, entry.index, booked.popleft()))
    elif upcoming := by_content[False, signature]:
      partition.promotions.append(MatchedFileRow(entry.row, entry.index, upcoming.popleft()))
    else:
      partition.to_insert.append(entry)
  return partition
