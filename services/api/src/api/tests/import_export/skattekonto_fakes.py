"""Stand-ins for skatteverket's dedup keys and split of a statement's rows, translated from skattekonto-dedup.ts, while they
are stubs."""

import hashlib
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

import pytest
from api.common.js_json import js_number
from api.skatteverket import service as skatteverket
from api.tests.ledger.owner_fakes import fake_if_stubbed


def _signature(row: Mapping[str, Any], amount: str) -> str:
  return f"{row['transaktionsdatum']}|{js_number(float(row[amount]))}|{row['transaktionstext']}"


def assign_file_dedup_keys(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  seen: dict[str, int] = defaultdict(int)
  keyed = []
  for index, row in enumerate(rows):
    signature = _signature(row, "belopp")
    seen[signature] += 1
    material = signature if seen[signature] == 1 else f"{signature}|{seen[signature]}"
    keyed.append({"row": row, "index": index, "dedup_key": f"h:{hashlib.sha256(material.encode()).hexdigest()}"})
  return keyed


def partition_file_rows(keyed: Sequence[Mapping[str, Any]], existing: Sequence[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
  stored: dict[tuple[bool, str], list[str]] = defaultdict(list)
  for row in existing:
    stored[row["status"] == "booked", _signature(row, "belopp_skatteverket")].append(row["id"])
  result: dict[str, list[dict[str, Any]]] = {"to_insert": [], "promotions": [], "duplicates": []}
  for entry in keyed:
    signature = _signature(entry["row"], "belopp")
    kind = next((name for name, booked in (("duplicates", True), ("promotions", False)) if stored[booked, signature]), None)
    if kind is None:
      result["to_insert"].append(dict(entry))
    else:
      result[kind].append({"row": entry["row"], "index": entry["index"], "existing_id": stored[kind == "duplicates", signature].pop(0)})
  return result


def install(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, skatteverket, "assign_file_dedup_keys", assign_file_dedup_keys)
  fake_if_stubbed(monkeypatch, skatteverket, "partition_file_rows", partition_file_rows)
