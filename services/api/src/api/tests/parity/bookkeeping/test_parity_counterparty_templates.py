"""Golden parity for bookkeeping.api.04: lib/bookkeeping/charset-repair.ts, the pure exports of
lib/bookkeeping/counterparty-templates.ts and lib/bookkeeping/category-mapping.ts.

Recorded by docs/port/tools/parity/record_bookkeeping_counterparty.py (the MappingResult builders through
bookkeeping_counterparty_oracle.ts, which returns a throw as {error: message}). Owner stubs (ledger's currency and
dimension helpers, documents' normalizeMerchantName and levenshteinDistance) are faked with their TS bodies while they
are stubs; normalizeCounterpartyName is recorded with Accounted's real normalizeMerchantName, so the fake is pinned too.
"""

from dataclasses import asdict
from typing import Any

import pytest
from api.bookkeeping import charset_repair
from api.bookkeeping import counterparty_templates as ct
from api.bookkeeping.category_mapping import (
  build_mapping_result_from_category,
  get_default_account_for_category,
  get_default_vat_treatment_for_category,
  get_expense_account_for_category,
)
from api.bookkeeping.service import CounterpartyTemplateMatch
from api.tests.bookkeeping.counterparty_fakes import fake_counterparty_owner_stubs
from api.tests.parity.conftest import UNDEFINED


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_counterparty_owner_stubs(monkeypatch)


def _undefined(value: Any) -> bool:
  return value is UNDEFINED or (type(value).__name__ == type(UNDEFINED).__name__ and repr(value) == "UNDEFINED")


def _js(value: Any) -> Any:
  """A recorded argument as the port reads it: an object key holding undefined is left out."""
  if isinstance(value, dict):
    return {k: _js(v) for k, v in value.items() if not _undefined(v)}
  if isinstance(value, list):
    return [_js(v) for v in value]
  return value


def _opt(value: Any) -> Any:
  """An optional TS parameter: undefined is the Python default (None)."""
  return None if _undefined(value) else _js(value)


def _fx(name: str) -> str:
  return f"bookkeeping/{name}.expected.json.gz"


@pytest.mark.parametrize(
  ("export", "fn"),
  [
    ("has_lost_byte", charset_repair.has_lost_byte),
    ("has_mojibake_signature", charset_repair.has_mojibake_signature),
    ("has_cp1252_artifact", charset_repair.has_cp1252_artifact),
    ("is_clean", charset_repair.is_clean),
    ("deaccent", charset_repair.deaccent),
    ("reverse_mojibake", charset_repair.reverse_mojibake),
    ("reverse_cp437_mojibake", charset_repair.reverse_cp437_mojibake),
  ],
)
def test_charset_repair_detectors_and_reversals(parity_fixture, assert_parity, export: str, fn: Any) -> None:
  assert_parity(fn, parity_fixture(_fx(f"charset_repair_{export}")))


def test_charset_repair_resolve_correct_name(parity_fixture, assert_parity) -> None:
  def resolve(corrupted: str, candidates: list[str]) -> Any:
    result = charset_repair.resolve_correct_name(corrupted, candidates)
    return asdict(result) if result is not None else None

  assert_parity(resolve, parity_fixture(_fx("charset_repair_resolve_correct_name")))


@pytest.mark.parametrize(
  ("name", "fn"),
  [
    ("counterparty_normalize_name", ct.normalize_counterparty_name),
    ("counterparty_names_counterparty", ct.names_counterparty),
    ("counterparty_token_set", ct.counterparty_token_set),
    ("counterparty_strip_trailing_noise", ct.strip_trailing_noise_tokens),
    ("counterparty_format_name", ct.format_counterparty_name),
    ("counterparty_calculate_confidence", ct.calculate_confidence),
    ("counterparty_resolve_source", ct.resolve_source),
    ("counterparty_legacy_direction", ct.legacy_template_direction),
    ("counterparty_pattern_direction", ct.pattern_direction),
  ],
)
def test_counterparty_pure_exports(parity_fixture, assert_parity, name: str, fn: Any) -> None:
  assert_parity(fn, parity_fixture(_fx(name)))


def _guarded(fn: Any) -> Any:
  try:
    return fn()
  except RuntimeError as err:
    return {"error": str(err)}


def test_counterparty_mapping(parity_fixture, assert_parity) -> None:
  def mapping(template: Any, method: Any, confidence: Any, transaction: Any, form: Any, registered: Any) -> Any:
    match = CounterpartyTemplateMatch(_js(template), method, confidence)
    return _guarded(lambda: ct.build_mapping_result_from_counterparty_template(match, _js(transaction), form, _opt(registered)))

  assert_parity(mapping, parity_fixture(_fx("counterparty_mapping")))


def test_category_mapping_build(parity_fixture, assert_parity) -> None:
  def build(category: Any, transaction: Any, is_business: Any, form: Any, treatment: Any, override: Any, registered: Any, kind: Any) -> Any:
    return _guarded(
      lambda: build_mapping_result_from_category(category, _js(transaction), is_business, form, _opt(treatment), _opt(override), _opt(registered), _opt(kind))
    )

  assert_parity(build, parity_fixture(_fx("category_mapping_build")))


def test_category_defaults(parity_fixture, assert_parity) -> None:
  assert_parity(get_default_account_for_category, parity_fixture(_fx("category_mapping_default_account")))
  assert_parity(get_expense_account_for_category, parity_fixture(_fx("category_mapping_expense_account")))
  assert_parity(lambda c, r: get_default_vat_treatment_for_category(c, _opt(r)), parity_fixture(_fx("category_mapping_default_vat_treatment")))
