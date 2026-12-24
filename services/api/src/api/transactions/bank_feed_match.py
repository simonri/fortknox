"""The one way an Enable Banking connection is matched to an Open Payments bank: by name (port of
src/lib/bank-feed/bank-match.ts, ported early by banking.delta.07). Neither side knows the other's id. Exact match first
(case and surrounding space aside), then containment either way.
"""

import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any

from api.common.js_regex import js_re
from api.common.zod import js_trim

_SPACES: re.Pattern[str] = js_re(r"\s+", "g")


def _normalize(name: str) -> str:
  return _SPACES.sub(" ", js_trim(unicodedata.normalize("NFC", name))).lower()


def match_bank_by_name[T: Mapping[str, Any]](name: str | None, banks: Sequence[T] | None) -> T | None:
  """matchBankByName: the bank in `banks` (each with a `name`) that `name` names, or None."""
  if not name or not banks:
    return None
  wanted = _normalize(name)
  if not wanted:
    return None
  for bank in banks:
    if _normalize(bank["name"]) == wanted:
      return bank
  for bank in banks:
    candidate = _normalize(bank["name"])
    if candidate and (wanted in candidate or candidate in wanted):
      return bank
  return None
