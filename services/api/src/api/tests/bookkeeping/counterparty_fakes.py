"""Owner stubs the category-mapping and counterparty-template ports call (bookkeeping.api.04), faked with their TS
bodies only while they are still PortStubs (fake_while_stubbed), so these tests run the real ports once ledger and
documents land: ledger's resolveSekAmount / buildCurrencyMetadata and dimension resolver (coerceDimensionsBag,
mergeDimensionBags, normalizeLineDimensions, dimensionsBagKey), and documents' normalizeMerchantName /
levenshteinDistance."""

from typing import Any

import pytest
from api.accounts import service as currency
from api.common.js_regex import js_re
from api.dimensions import service as dimensions
from api.documents import service as documents
from api.tests.bookkeeping.booking_template_fakes import fake_currency_owner_stubs
from api.tests.bookkeeping.engine_fakes import coerce_dimensions_bag, dimensions_bag_key, normalize_line_dimensions
from api.tests.tenancy.conftest import fake_while_stubbed


def build_currency_metadata(currency_code: str | None, amount_in_currency: Any, exchange_rate: Any) -> dict[str, Any]:
  """currency-utils.ts buildCurrencyMetadata."""
  if not currency_code or currency_code == "SEK":
    return {}
  out: dict[str, Any] = {"currency": currency_code}
  if amount_in_currency is not None:
    out["amount_in_currency"] = amount_in_currency
  if exchange_rate is not None and exchange_rate > 0:
    out["exchange_rate"] = exchange_rate
  return out


def merge_dimension_bags(base: dict[str, str] | None = None, override: dict[str, str] | None = None) -> dict[str, str] | None:
  """dimension-resolver.ts mergeDimensionBags."""
  if not base and not override:
    return None
  merged = normalize_line_dimensions({"dimensions": {**(base or {}), **(override or {})}})
  return merged or None


_SPECIAL = js_re(r"[^\w\såäöé]", "g")
_COMPANY_SUFFIX = js_re(r"\b(ab|hb|kb|ek|för|stiftelse)\b", "g")
_WHITESPACE = js_re(r"\s+", "g")
_TRIM = js_re(r"^\s+|\s+$", "g")


def normalize_merchant_name(name: str) -> str:
  """core-receipt-matcher.ts normalizeMerchantName (JS regex semantics through js_re)."""
  s = _SPECIAL.sub("", name.lower())
  s = _COMPANY_SUFFIX.sub("", s)
  s = _WHITESPACE.sub(" ", s)
  return _TRIM.sub("", s)


def _utf16(s: str) -> list[int]:
  data = s.encode("utf-16-le", "surrogatepass")
  return [int.from_bytes(data[i : i + 2], "little") for i in range(0, len(data), 2)]


def levenshtein_distance(str1: str, str2: str) -> int:
  """core-receipt-matcher.ts levenshteinDistance, over UTF-16 code units."""
  a, b = _utf16(str1), _utf16(str2)
  previous = list(range(len(b) + 1))
  for i in range(1, len(a) + 1):
    current = [i] + [0] * len(b)
    for j in range(1, len(b) + 1):
      cost = 0 if a[i - 1] == b[j - 1] else 1
      current[j] = min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost)
    previous = current
  return previous[len(b)]


def fake_counterparty_owner_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_currency_owner_stubs(monkeypatch)
  fake_while_stubbed(monkeypatch, currency, "build_currency_metadata", build_currency_metadata, "SEK", None, None)
  fake_while_stubbed(monkeypatch, dimensions, "normalize_line_dimensions", normalize_line_dimensions, {})
  fake_while_stubbed(monkeypatch, dimensions, "coerce_dimensions_bag", coerce_dimensions_bag, None)
  fake_while_stubbed(monkeypatch, dimensions, "merge_dimension_bags", merge_dimension_bags, None, None)
  fake_while_stubbed(monkeypatch, dimensions, "dimensions_bag_key", dimensions_bag_key, {})
  fake_while_stubbed(monkeypatch, documents, "normalize_merchant_name", normalize_merchant_name, "x")
  fake_while_stubbed(monkeypatch, documents, "levenshtein_distance", levenshtein_distance, "a", "b")
