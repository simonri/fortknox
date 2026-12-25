"""Dedup identity of skattekonto_transactions rows (src/lib/skatteverket/skattekonto-dedup.ts).

Two producers write the table, the API sync and the file importer of skattekontoutdrag, and both must compute byte-identical
keys or every row doubles on the next sync:

- `id:<transaktionsidentitet>` when Skatteverket's stable id is there (always on tidigare rows, sometimes on kommande);
- `h:sha256(transaktionsdatum|beloppSkatteverket|transaktionstext)` when it is not: other kommande rows and every file row.

The amount is written as JavaScript prints the number (500, not 500.00). The format is stored: never change it."""

import hashlib
from collections.abc import Mapping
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
  return f"h:{hashlib.sha256(signature.encode()).hexdigest()}"
