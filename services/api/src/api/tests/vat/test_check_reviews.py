"""Port of src/lib/vat/__tests__/check-reviews.test.ts.

The findings a review reads come from reports (runVatDeclarationChecks, withRcBasisGapFindings), which is not ported yet:
they are Accounted's own answers for this suite's declarations, recorded with the fingerprints in
tests/parity/vat/review_findings.expected.json.gz (docs/port/tools/parity/record_vat_filed_periods.py)."""

import copy
import re
from collections.abc import Sequence
from functools import cache
from typing import Any

from api.tests.parity.conftest import ParityFixture, load_parity
from api.vat.check_reviews import (
  VatCheckReview,
  VatCheckReviewInputs,
  apply_vat_check_reviews,
  is_reviewable_vat_check,
  unreviewed_vat_checks,
  vat_check_fingerprint,
)

RUTOR = "05 06 07 08 10 11 12 20 21 22 23 24 30 31 32 35 36 37 38 39 40 41 42 48 49 50 60 61 62".split()

type Declaration = dict[str, Any]
type Gaps = list[dict[str, Any]] | None


def declaration(overrides: dict[str, float] | None = None, rc_input: float = 300, basis25: float = 1200, **extra: Any) -> Declaration:
  """The crm#1171 shape in small: three purchases carry fiktiv moms on 2614 with no basis of their own (their fiktiv moms came
  in through a Fortnox rättelse), and one collective rättelseverifikat books the basis for all three on 4531. The period
  matches per momssats, so the per-verifikat gaps are advisory."""
  return {
    "period": {"type": "yearly", "year": 2026, "period": 1, "start": "2025-10-19", "end": "2026-09-30"},
    "rutor": {**{f"ruta{n}": 0 for n in RUTOR}, "ruta22": basis25, "ruta30": 300, "ruta48": rc_input, "ruta49": 300 - rc_input, **(overrides or {})},
    "rcInputAccountTotals": {"2645": {"debit": rc_input, "credit": 0}},
    "rcBasisByRate": {"r25": basis25, "r12": 0, "r6": 0},
    "revenueAccountsWithoutRuta": [],
    **extra,
  }


def gap(entry_id: str, amount: float, missing: float) -> dict[str, Any]:
  return {"entryId": entry_id, "rcOutputAccount": "2614", "rcOutputAmount": amount, "missingBasisAmount": missing}


GAPS = [gap("je-a9", 100, 400), gap("je-a10", 150, 600), gap("je-a54", 50, 200)]


@cache
def _recorded() -> ParityFixture:
  return load_parity("vat/review_findings.expected.json.gz")


def checks_for(decl: Declaration, gaps: Gaps) -> list[dict[str, Any]]:
  """The web view's composition: the shared checks folded with the scan."""
  return next(copy.deepcopy(case.result["checks"]) for case in _recorded().cases if case.args == [decl, gaps])


def inputs_for(decl: Declaration, gaps: Gaps) -> VatCheckReviewInputs:
  return {"declaration": decl, "gaps": gaps}


def finding(decl: Declaration, gaps: Gaps, code: str) -> dict[str, Any]:
  return next(check for check in checks_for(decl, gaps) if check["code"] == code)


def review_of(code: str, fingerprint: str) -> VatCheckReview:
  return {
    "check_code": code,
    "fingerprint": fingerprint,
    "reviewed_at": "2026-10-15T09:00:00Z",
    "reviewed_by": "user-1",
    "reviewed_by_label": "Fredrik",
    "note": "Basbeloppet är bokat i A61",
    "source": "web",
  }


def is_filing_blocked(checks: Sequence[Any]) -> bool:
  """isFilingBlocked of reports' vat-filing-gate.ts: any ERROR."""
  return any(check["status"] == "ERROR" for check in checks)


class TestIsReviewableVatCheck:
  def test_accepts_the_advisory_rc_basis_missing_once_the_scan_has_answered(self) -> None:
    check = finding(declaration(), GAPS, "RC_BASIS_MISSING")
    assert check["status"] == "WARNING"
    assert is_reviewable_vat_check(check, inputs_for(declaration(), GAPS))

  def test_refuses_the_scan_unavailable_rc_basis_missing(self) -> None:
    check = finding(declaration(), None, "RC_BASIS_MISSING")
    assert check["status"] == "WARNING"
    assert not is_reviewable_vat_check(check, inputs_for(declaration(), None))

  def test_refuses_every_error(self) -> None:
    # No basis anywhere: the FK004 shape, blocking.
    decl = declaration({"ruta22": 0}, 300, 0)
    check = finding(decl, GAPS, "RC_BASIS_MISSING")
    assert check["status"] == "ERROR"
    assert not is_reviewable_vat_check(check, inputs_for(decl, GAPS))

  def test_accepts_a_partial_input_vat_shortfall_refuses_one_with_none_at_all(self) -> None:
    partial = declaration(None, 100)
    assert is_reviewable_vat_check(finding(partial, [], "RC_INPUT_VAT_MISMATCH"), inputs_for(partial, []))
    none = declaration(None, 0)
    assert not is_reviewable_vat_check(finding(none, [], "RC_INPUT_VAT_MISMATCH"), inputs_for(none, []))


class TestVatCheckFingerprint:
  decl = declaration()

  def of(self, decl: Declaration, gaps: Gaps) -> str:
    return vat_check_fingerprint(finding(self.decl, GAPS, "RC_BASIS_MISSING"), inputs_for(decl, gaps))

  @property
  def base(self) -> str:
    return self.of(self.decl, GAPS)

  def test_is_versioned_and_stable(self) -> None:
    assert re.fullmatch(r"v1:[0-9a-f]{16}", self.base)
    assert self.of(declaration(), copy.deepcopy(GAPS)) == self.base
    # The web view reads the same payload and must get the same print: the recording holds the TS's.
    recorded = next(case for case in _recorded().cases if case.args == [self.decl, GAPS])
    codes = [check["code"] for check in recorded.result["checks"]]
    assert recorded.result["fingerprints"][codes.index("RC_BASIS_MISSING")] == self.base

  def test_does_not_depend_on_the_order_of_the_gaps(self) -> None:
    assert self.of(self.decl, GAPS[::-1]) == self.base

  def test_changes_with_a_new_gap_a_changed_amount_or_a_changed_basis_box(self) -> None:
    assert self.of(self.decl, [*GAPS, gap("je-a60", 25, 100)]) != self.base
    assert self.of(self.decl, [{**GAPS[0], "rcOutputAmount": 101}, *GAPS[1:]]) != self.base
    assert self.of(declaration({"ruta22": 1100, "ruta21": 100}), GAPS) != self.base
    assert self.of({**self.decl, "rcBasisByRate": {"r25": 1200.5, "r12": 0, "r6": 0}}, GAPS) != self.base

  def test_ignores_a_ruta_the_finding_is_not_computed_from(self) -> None:
    assert self.of(declaration({"ruta05": 50000, "ruta10": 12500}), GAPS) == self.base

  def test_reads_the_2645_2647_totals_for_an_input_vat_shortfall(self) -> None:
    partial = declaration(None, 100)
    mismatch = finding(partial, [], "RC_INPUT_VAT_MISMATCH")
    after = {**partial, "rcInputAccountTotals": {"2645": {"debit": 120, "credit": 0}}}
    assert vat_check_fingerprint(mismatch, inputs_for(after, [])) != vat_check_fingerprint(mismatch, inputs_for(partial, []))


def test_a_vat_account_without_ruta_is_reviewable_keyed_to_its_accounts_and_amounts_only() -> None:
  # OSS moms on a 2619 from an older chart belongs on no ruta: reviewing the warning is the way out, and the review lapses when
  # the amount moves.
  account = {"account_number": "2619", "account_name": "Utgående moms OSS", "amount": 812.5}
  decl = declaration(vatAccountsWithoutRuta=[{**account, "amount": 812.5}])
  check = next(
    check
    for case in _recorded().cases
    if case.args[0].get("vatAccountsWithoutRuta") == [account] and case.args[1] == []
    for check in case.result["checks"]
    if check["code"] == "VAT_ACCOUNT_WITHOUT_RUTA"
  )
  assert is_reviewable_vat_check(check, inputs_for(decl, []))
  base = vat_check_fingerprint(check, inputs_for(decl, []))
  moved = {**decl, "vatAccountsWithoutRuta": [{**account, "amount": 900}]}
  assert vat_check_fingerprint(check, inputs_for(moved, [])) != base
  other_list = {**decl, "revenueAccountsWithoutRuta": [{"account_number": "3543", "account_name": "X", "amount": 1}]}
  assert vat_check_fingerprint(check, inputs_for(other_list, [])) == base


class TestApplyVatCheckReviews:
  def rc_review(self) -> VatCheckReview:
    decl = declaration()
    return review_of("RC_BASIS_MISSING", vat_check_fingerprint(finding(decl, GAPS, "RC_BASIS_MISSING"), inputs_for(decl, GAPS)))

  def test_quiets_the_reviewed_advisory_and_keeps_every_other_finding(self) -> None:
    decl = declaration(None, 100)
    checks, inputs = checks_for(decl, GAPS), inputs_for(decl, GAPS)
    rc = next(check for check in checks if check["code"] == "RC_BASIS_MISSING")
    reviewed = apply_vat_check_reviews(checks, [review_of("RC_BASIS_MISSING", vat_check_fingerprint(rc, inputs))], inputs)
    by_code = {check["code"]: check for check in reviewed}
    assert by_code["RC_BASIS_MISSING"]["review"] == {
      "reviewed_at": "2026-10-15T09:00:00Z",
      "reviewed_by": "user-1",
      "reviewed_by_label": "Fredrik",
      "note": "Basbeloppet är bokat i A61",
      "source": "web",
    }
    assert "review" not in by_code["RC_INPUT_VAT_MISMATCH"]
    assert [check["code"] for check in unreviewed_vat_checks(reviewed)] == ["RC_INPUT_VAT_MISMATCH"]
    assert is_filing_blocked(reviewed) == is_filing_blocked(checks)

  def test_lapses_when_the_figures_change(self) -> None:
    later = declaration({"ruta22": 1300, "ruta30": 325, "ruta48": 325, "ruta49": 0}, 325, 1300)
    later_gaps = [*GAPS, gap("je-a62", 25, 100)]
    checks = apply_vat_check_reviews(checks_for(later, later_gaps), [self.rc_review()], inputs_for(later, later_gaps))
    rc = next(check for check in checks if check["code"] == "RC_BASIS_MISSING")
    assert rc["status"] == "WARNING"
    assert "review" not in rc

  def test_never_attaches_to_an_error_even_with_a_review_stored(self) -> None:
    # The collective rättelse is reversed: the basis is gone, the gaps block.
    broken = declaration({"ruta22": 0}, 300, 0)
    checks = apply_vat_check_reviews(checks_for(broken, GAPS), [self.rc_review()], inputs_for(broken, GAPS))
    assert not any("review" in check for check in checks)
    assert is_filing_blocked(checks)

  def test_passes_the_list_through_untouched_without_reviews(self) -> None:
    checks = checks_for(declaration(), GAPS)
    assert apply_vat_check_reviews(checks, [], inputs_for(declaration(), GAPS)) is checks
