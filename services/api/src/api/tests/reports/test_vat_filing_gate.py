"""The filing gate of the momsdeklaration (src/lib/reports/__tests__/vat-filing-gate.test.ts). Its full texts are pinned against Node
in tests/parity/reports/test_parity_vat_checks.py."""

import re
from decimal import Decimal
from typing import Any

import pytest
from api.reports.vat_declaration import RUTOR
from api.reports.vat_declaration_checks import VatDeclarationCheck
from api.reports.vat_filing_gate import (
  RC_BASIS_ACCOUNTS_BY_RATE,
  RcGapDowngradeEvidence,
  is_filing_blocked,
  rc_basis_gap_advisory_finding,
  rc_basis_gap_finding,
  rc_basis_scan_unavailable_finding,
  rc_basis_totals_by_rate,
  with_rc_basis_gap_findings,
)

BASIS_MISSING: VatDeclarationCheck = {"code": "RC_BASIS_MISSING", "status": "ERROR", "message": "aggregate finding"}
OUTPUT_MISSING: VatDeclarationCheck = {"code": "RC_OUTPUT_MISSING", "status": "ERROR", "message": "aggregate surplus finding"}
INPUT_WARNING: VatDeclarationCheck = {"code": "RC_INPUT_VAT_MISMATCH", "status": "WARNING", "message": "warning finding"}
UNRATED = re.compile(r"Obs: en del av ruta 20-24 .*ingen Standard moms på 25, 12 eller 6 %.*under Standard moms .*kontoplanen")


def evidence(basis: dict[str, Any] | None = None, /, **rutor: Any) -> RcGapDowngradeEvidence:
  """evidence({"r25": 1000}, r20=1000): the basis per momssats and the rutor, every other figure zero."""
  figures = {**dict.fromkeys(RUTOR, 0), **{f"ruta{name[1:]}": amount for name, amount in rutor.items()}}
  return {"rutor": figures, "rcBasisByRate": {"r25": 0, "r12": 0, "r6": 0, **(basis or {})}}


def gaps(count: int, of: RcGapDowngradeEvidence | None = None, /, *checks: VatDeclarationCheck) -> list[VatDeclarationCheck]:
  return with_rc_basis_gap_findings(checks, {"status": "scanned", "gapCount": count}, of)


class TestTheGapFinding:
  def test_no_gaps_add_nothing(self) -> None:
    assert gaps(0) == []
    assert gaps(0, None, INPUT_WARNING) == [INPUT_WARNING]

  def test_a_scan_still_running_says_nothing(self) -> None:
    assert with_rc_basis_gap_findings([], {"status": "pending"}) == []

  def test_gaps_the_aggregate_check_absorbed_block(self) -> None:
    [finding] = gaps(2)
    assert (finding["code"], finding["status"]) == ("RC_BASIS_MISSING", "ERROR")
    assert "2 verifikationer" in finding["message"]

  def test_comes_after_the_other_findings_and_leaves_their_list_alone(self) -> None:
    checks = [INPUT_WARNING]
    findings = with_rc_basis_gap_findings(checks, {"status": "scanned", "gapCount": 1})
    assert findings[0] == INPUT_WARNING
    assert "1 verifikation " in findings[1]["message"]
    assert checks == [INPUT_WARNING]

  def test_is_not_said_twice(self) -> None:
    assert gaps(3, None, BASIS_MISSING) == [BASIS_MISSING]

  def test_names_the_rutor_and_the_rejection_code(self) -> None:
    finding = rc_basis_gap_finding(1)
    assert "ruta 20-24" in finding["message"]
    assert "FK004" in finding["message"]
    assert "ruta20" in finding.get("rutor", [])

  @pytest.mark.parametrize(
    ("count", "subject", "remedy"),
    [(1, "1 verifikation i perioden", "Korrigera verifikationen i"), (5, "5 verifikationer i perioden", "Korrigera verifikationerna i")],
  )
  def test_singular_and_plural(self, count: int, subject: str, remedy: str) -> None:
    message = rc_basis_gap_finding(count)["message"]
    assert subject in message
    assert remedy in message


# A refund correction chain left the period consistent per rate while three correcting verifikat carry fiktiv moms alone.
CONSISTENT = evidence({"r25": 7750.36}, r21=7750.36, r30=1937.59)


class TestTheTier:
  def test_warns_when_the_basis_matches_the_moms_per_rate(self) -> None:
    findings = gaps(3, CONSISTENT)
    assert [(finding["code"], finding["status"]) for finding in findings] == [("RC_BASIS_MISSING", "WARNING")]
    assert "rättelseverifikat" in findings[0]["message"]
    assert not is_filing_blocked(findings)

  def test_reads_decimals_as_the_declaration_gives_them(self) -> None:
    assert gaps(1, evidence({"r25": Decimal("7750.36")}, r21=Decimal("7750.36"), r30=Decimal("1937.59")))[0]["status"] == "WARNING"

  @pytest.mark.parametrize(
    "of",
    [
      pytest.param(evidence({"r25": 398500}, r21=398500, r30=100000), id="a shortfall inside the aggregate tolerance"),
      pytest.param(evidence({"r25": 100000}, r21=100000, r31=12000, r48=4800), id="a 25 % basis cannot vouch for 12 % moms"),
      pytest.param(evidence({"r25": 10000, "r12": -10500}, r30=2500, r31=-1260), id="a negative moms ruta"),
      pytest.param(evidence({"r25": 9000}, r21=9000, r30=1937.59), id="a surplus at the same rate"),
      pytest.param(evidence({"r25": 7749.85}, r21=7750.36, r30=1937.59), id="just past the öre tolerance"),
      pytest.param({**CONSISTENT, "rcBasisByRate": {"r25": 7750.36}}, id="a rate missing"),
      pytest.param(evidence({"r25": "7750.36"}, r21=7750.36, r30=1937.59), id="a rate that is text"),
      pytest.param(evidence({"r25": 7750.36}, r21=7750.36, r30=float("nan")), id="moms that is no number"),
      pytest.param(None, id="no evidence"),
    ],
  )
  def test_blocks_on(self, of: RcGapDowngradeEvidence | None) -> None:
    findings = gaps(2, of)
    assert [finding["status"] for finding in findings] == ["ERROR"]
    assert is_filing_blocked(findings)

  def test_ore_drift_still_only_warns(self) -> None:
    assert gaps(1, evidence({"r25": 7750.06}, r21=7750.36, r30=1937.59))[0]["status"] == "WARNING"

  def test_never_says_the_basis_holds_beside_an_error_that_says_it_does_not(self) -> None:
    assert [finding["status"] for finding in gaps(1, CONSISTENT, OUTPUT_MISSING)] == ["ERROR", "ERROR"]


class TestRcBasisTotalsByRate:
  def test_nets_the_basis_accounts_per_rate(self) -> None:
    totals = {
      number: {"debit": Decimal(debit), "credit": Decimal(credit)}
      for number, debit, credit in (("4535", "1000.005", 200), ("4515", 500, 0), ("4536", 300, 50), ("4517", 0, 75), ("2614", 0, 999))
    }
    assert rc_basis_totals_by_rate(totals) == {"r25": Decimal("1300.01"), "r12": 250, "r6": -75}

  def test_is_zero_without_totals(self) -> None:
    assert rc_basis_totals_by_rate({}) == {"r25": 0, "r12": 0, "r6": 0}

  def test_holds_each_of_the_fifteen_basis_accounts_once(self) -> None:
    accounts = sorted(account for of_rate in RC_BASIS_ACCOUNTS_BY_RATE.values() for account in of_rate)
    assert accounts == [f"{family}{rate}" for family, rates in (("441", "567"), ("442", "567"), ("451", "567"), ("453", "123567")) for rate in rates]


class TestTheAdvisory:
  def test_singular_and_plural(self) -> None:
    one = rc_basis_gap_advisory_finding(1)["message"]
    assert "1 verifikation i perioden" in one
    assert "verifikationerna i listan" in one
    assert "per momssats" in one
    assert "3 verifikationer i perioden" in rc_basis_gap_advisory_finding(3)["message"]

  def test_says_where_the_basis_is_and_why_not_to_correct(self) -> None:
    """crm#1171."""
    finding = rc_basis_gap_advisory_finding(13)
    for said in (
      "basbeloppet finns i ett annat verifikat i perioden",
      "markera varningen som granskad",
      "Korrigera inte verifikationerna i listan",
      "räknas basbeloppet två gånger",
    ):
      assert said in finding["message"]
    assert not re.search("[\N{EN DASH}\N{EM DASH}]", finding["message"])
    assert (finding["code"], finding["status"]) == ("RC_BASIS_MISSING", "WARNING")


class TestAFailedScan:
  def test_is_a_warning_so_nothing_claims_all_is_well(self) -> None:
    findings = with_rc_basis_gap_findings([], {"status": "unavailable"})
    assert findings == [rc_basis_scan_unavailable_finding()]
    assert findings[0]["status"] == "WARNING"
    assert "kunde inte köras" in findings[0]["message"]
    assert "listan nedan" in findings[0]["message"]
    assert not is_filing_blocked(findings)

  def test_adds_nothing_to_a_finding_that_blocks(self) -> None:
    assert with_rc_basis_gap_findings([BASIS_MISSING], {"status": "unavailable"}) == [BASIS_MISSING]


class TestIsFilingBlocked:
  def test_warnings_do_not_block_and_any_error_does(self) -> None:
    assert not is_filing_blocked([])
    assert not is_filing_blocked([INPUT_WARNING])
    assert is_filing_blocked([INPUT_WARNING, BASIS_MISSING])


class TestBasisAtNoMomssats:
  """An account whose momskod reports ruta 20-24 without a Standard moms of 25, 12 or 6 % (crm#1096)."""

  def test_the_gap_finding_points_at_the_kontoplan(self) -> None:
    [finding] = gaps(1, evidence(r20=1000, r30=250, r48=250))
    assert finding["status"] == "ERROR"
    assert UNRATED.search(finding["message"])

  def test_so_does_missing_output_vat_and_no_other_finding(self) -> None:
    surplus, warning = gaps(0, evidence({"r25": 1000}, r20=1000, r21=1000, r30=250), OUTPUT_MISSING, INPUT_WARNING)
    assert surplus["code"] == "RC_OUTPUT_MISSING"
    assert surplus["message"].startswith("aggregate surplus finding Obs: ")
    assert UNRATED.search(surplus["message"])
    assert warning == INPUT_WARNING

  def test_nor_does_a_gap_that_only_warns(self) -> None:
    [finding] = gaps(1, evidence({"r25": 1000}, r20=500, r21=1000, r30=250))
    assert finding["status"] == "WARNING"
    assert "Obs:" not in finding["message"]

  @pytest.mark.parametrize(
    "of",
    [
      pytest.param(evidence({"r25": 398500}, r21=398500, r30=100000), id="every basis has a rate"),
      pytest.param(evidence(r20=float("nan"), r30=250), id="a ruta that is no number"),
      pytest.param(evidence({"r25": "5"}, r20=1000, r30=250), id="a rate that is text"),
      pytest.param(None, id="no evidence"),
    ],
  )
  def test_is_not_said_of(self, of: RcGapDowngradeEvidence | None) -> None:
    [finding] = gaps(1, of)
    assert finding["status"] == "ERROR"
    assert "Obs:" not in finding["message"]
