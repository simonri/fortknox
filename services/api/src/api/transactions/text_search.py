"""The free-text search over bank rows (port of src/lib/transactions/text-search.ts, ported early by banking.delta.03)."""

import re
from collections.abc import Sequence
from typing import Any, Literal

from api.common.zod import js_trim

TRANSACTION_SEARCH_MIN_CHARS = 2
"""Shortest term the bank-row search sends to the database."""

type TransactionSearchColumn = Literal["description", "merchant_name", "reference"]

_STRIPPED = re.compile(r"[%*,()\\]")


def transaction_text_search_filter(
  term: str, columns: Sequence[TransactionSearchColumn] = ("description", "merchant_name"), *, alias: str = "t"
) -> tuple[str, dict[str, Any]] | None:
  """The SQL condition (with its parameters) that matches a free-text term against a bank row's description or merchant
  name (or the text columns a caller names), or None for a term too short to search.

  The TS built a PostgREST `.or()` filter and blanked its structural characters and the LIKE wildcards `%`, `*` and
  `\\` first. The term is a bound parameter here; the same characters are blanked so a search answers the same rows."""
  safe = js_trim(_STRIPPED.sub(" ", term))
  if len(safe.encode("utf-16-le", "surrogatepass")) // 2 < TRANSACTION_SEARCH_MIN_CHARS:
    return None
  return "(" + " OR ".join(f"{alias}.{column} ILIKE :search_term" for column in columns) + ")", {"search_term": f"%{safe}%"}
