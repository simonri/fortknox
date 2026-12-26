"""Port of src/lib/invariants/__tests__/org-number-cross-path.test.ts: the three Skatteverket- and Bolagsverket-bound
export paths must agree about what a valid org number is.

Two paths belong to modules not ported yet (skatteverket's formatRedovisare, salary's AGI generator), so every case is
needs_stub but the preflight's own; the AGI fixture is the TS's, in the camelCase shape the generator reads, for its
owner to adapt to the ported signature.
"""

from typing import Any

import pytest
from api.closing.service import run_preflight_checks
from api.tests.annual_report.ixbrl_inputs import make_input

AB_10 = "5560125790"

EQUIVALENT_FORMS = ["5560125790", "556012-5790", "556012 5790", "165560125790"]

STUBS = pytest.mark.needs_stub(
  ", ".join(
    [
      "api.skatteverket.service.format_redovisare",
      "api.salary.service.generate_agi_xml",
    ]
  )
)


def agi_company(org_number: str) -> dict[str, Any]:
  return {
    "orgNumber": org_number,
    "entityType": "aktiebolag",
    "companyName": "Testbolaget AB",
    "periodYear": 2025,
    "periodMonth": 3,
    "contactName": "Test Testsson",
    "contactPhone": "0700000000",
    "contactEmail": "test@example.com",
  }


def ixbrl_input(org_number: str) -> dict[str, Any]:
  ixbrl = make_input()
  ixbrl["company"]["org_number"] = org_number
  return ixbrl


def ixbrl_rejects(org_number: str) -> bool:
  return any(issue["code"] == "1035" for issue in run_preflight_checks(ixbrl_input(org_number))["issues"])


class TestTheIxbrlPreflight:
  """Its half of the cases below."""

  @pytest.mark.parametrize("form", EQUIVALENT_FORMS)
  def test_accepts_every_equivalent_form(self, form: str) -> None:
    assert not ixbrl_rejects(form)

  @pytest.mark.parametrize("bad", ["5560125790x", "55601"], ids=["stray characters", "too short"])
  def test_rejects_what_is_no_org_number(self, bad: str) -> None:
    assert ixbrl_rejects(bad)

  def test_warns_of_a_bad_check_digit(self) -> None:
    [issue] = [issue for issue in run_preflight_checks(ixbrl_input("5560125791"))["issues"] if issue["code"] == "1035"]
    assert issue["severity"] == "warn"


def redovisare_rejects(org_number: str) -> bool:
  from api.skatteverket.service import format_redovisare

  try:
    format_redovisare(org_number, "aktiebolag")
  except Exception:
    return True
  return False


def agi_rejects(org_number: str) -> bool:
  from api.salary.service import generate_agi_xml

  try:
    generate_agi_xml(agi_company(org_number), [], {"totalTax": 0, "totalAvgifterBasis": 0, "totalAvgifterAmount": 0})
  except Exception:
    return True
  return False


@STUBS
class TestTheThreeExportPathsAgree:
  @pytest.mark.parametrize("form", EQUIVALENT_FORMS)
  def test_accepts_every_equivalent_form_everywhere(self, form: str) -> None:
    assert not redovisare_rejects(form), "SRU redovisare conversion"
    assert not ixbrl_rejects(form), "årsredovisning preflight"
    assert not agi_rejects(form), "AGI generator"

  def test_produces_the_same_redovisare_identity_from_every_equivalent_form(self) -> None:
    from api.skatteverket.service import format_redovisare

    identities = [format_redovisare(form, "aktiebolag") for form in EQUIVALENT_FORMS]
    assert len(set(identities)) == 1, identities
    assert identities[0] == "165560125790"

  @pytest.mark.parametrize("bad", ["5560125790x", "55601"], ids=["stray characters", "too short"])
  def test_rejects_on_every_path_that_validates(self, bad: str) -> None:
    assert redovisare_rejects(bad), "SRU redovisare conversion"
    assert ixbrl_rejects(bad), "årsredovisning preflight"
    assert agi_rejects(bad), "AGI generator"

  def test_surfaces_a_bad_check_digit_without_blocking_the_filing(self) -> None:
    bad_check_digit = "5560125791"
    result = run_preflight_checks(ixbrl_input(bad_check_digit))
    org_issues = [issue for issue in result["issues"] if issue["code"] == "1035"]
    assert len(org_issues) == 1
    # Warn, not error: surfaced to the user, but Skicka in is not blocked on an unverified domain assumption.
    assert org_issues[0]["severity"] == "warn"
    assert not any(issue["code"] == "1035" for issue in result["errors"])
    # Export-time conversion stays permissive by design.
    assert not redovisare_rejects(bad_check_digit), "SRU redovisare conversion"

  def test_the_canonical_form_is_what_the_display_helper_round_trips_to(self) -> None:
    from api.skatteverket.service import format_redovisare

    assert format_redovisare(AB_10, "aktiebolag") == "165560125790"
