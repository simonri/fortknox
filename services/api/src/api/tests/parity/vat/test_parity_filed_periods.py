"""Parity of what reads a filed momsperiod with Accounted (recorded by docs/port/tools/parity/record_vat_filed_periods.py):
review fingerprints and the reviewable rule, the instant changes count from, how a verifikat moves the rutor, the lock of a
filed period, and the moms a scanned document states."""

import dataclasses
from decimal import Decimal
from typing import Any

from api.money import from_double
from api.reports.vat_declaration import DeferralShare, read_deferred_sale_lines
from api.vat.check_reviews import is_reviewable_vat_check, vat_check_fingerprint
from api.vat.document_vat import stated_vat_from_extraction
from api.vat.filed_period_changes import baseline_after_imports, filing_baseline
from api.vat.filed_period_lock import filed_period_lock
from api.vat.voucher_vat_impact import momsredovisning_shape_of_lines, rutor_change_of_lines


def _defined(value: Any) -> Any:
  """The recorded args with `undefined` as Python has it: a key left out, None as an argument."""
  if repr(value) == "UNDEFINED":
    return None
  if isinstance(value, dict):
    return {key: _defined(item) for key, item in value.items() if repr(item) != "UNDEFINED"}
  return [_defined(item) for item in value] if isinstance(value, list) else value


def _exact(value: Any) -> Any:
  if isinstance(value, float):
    return from_double(value)
  if dataclasses.is_dataclass(value) and not isinstance(value, type):
    return _exact(dataclasses.asdict(value))
  if isinstance(value, dict):
    return {key: _exact(item) for key, item in value.items()}
  return [_exact(item) for item in value] if isinstance(value, list | tuple) else value


def _lines(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [{**line, "debit_amount": Decimal(line["debit_amount"]), "credit_amount": Decimal(line["credit_amount"])} for line in lines]


def test_check_reviews_match_ts(parity_fixture: Any) -> None:
  fixture = parity_fixture("vat/review_findings.expected.json.gz")
  codes = set()
  for case in fixture.cases:
    declaration, gaps = _defined(case.args)
    inputs = {"declaration": declaration, "gaps": gaps}
    checks = _defined(case.result["checks"])
    codes |= {check["code"] for check in checks}
    assert [is_reviewable_vat_check(check, inputs) for check in checks] == case.result["reviewable"], case.args
    assert [vat_check_fingerprint(check, inputs) for check in checks] == case.result["fingerprints"], case.args
  assert {"RC_BASIS_MISSING", "RC_INPUT_VAT_MISMATCH", "REVENUE_ACCOUNT_WITHOUT_RUTA", "VAT_ACCOUNT_WITHOUT_RUTA"} <= codes


def test_filing_baseline_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(
    lambda filing, signed: filing_baseline(filing["filed_on"], filing["period_end"], signed),
    parity_fixture("vat/filing_baseline.expected.json.gz"),
    args=_defined,
  )


def test_baseline_after_imports_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(baseline_after_imports, parity_fixture("vat/baseline_after_imports.expected.json.gz"))


def test_read_deferred_sale_lines_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  def read(entry_id: str, lines: list[Any], shares: dict[str, Any]) -> Any:
    by_entry = {entry: [DeferralShare(**share) for share in of] for entry, of in shares.items()}
    return _exact(read_deferred_sale_lines(entry_id, _lines(lines), by_entry))

  assert_parity(read, parity_fixture("vat/read_deferred_sale_lines.expected.json.gz"), signed_zero=False)


def test_rutor_change_of_lines_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  def change(lines: list[Any], own: dict[str, Any], explicit: list[str]) -> Any:
    return rutor_change_of_lines(_lines(lines), {"mappingByAccount": own, "explicitAccounts": set(explicit)})

  assert_parity(change, parity_fixture("vat/rutor_change_of_lines.expected.json.gz"), signed_zero=False)


def test_momsredovisning_shape_of_lines_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(momsredovisning_shape_of_lines, parity_fixture("vat/momsredovisning_shape_of_lines.expected.json.gz"))


def test_stated_vat_from_extraction_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(
    lambda extracted, rates: _exact(stated_vat_from_extraction(extracted, rates)),
    parity_fixture("vat/stated_vat_from_extraction.expected.json.gz"),
    args=_defined,
  )


def test_filed_period_lock_matches_ts(parity_fixture: Any, assert_parity: Any) -> None:
  names = {"lock_through": "lockThrough", "open_year_end": "openYearEnd"}

  def lock(period_end: str, locked_through: str | None, years: list[Any]) -> Any:
    return {names.get(key, key): value for key, value in filed_period_lock(period_end, locked_through, years).items()}

  assert_parity(lock, parity_fixture("vat/filed_period_lock.expected.json.gz"), args=_defined)
