"""Port of src/lib/invariants/__tests__/org-number-cross-path.test.ts: the four Skatteverket- and Bolagsverket-bound
export paths must agree about what a valid org number is.

All four paths belong to modules not ported yet (skatteverket's formatRedovisare, salary's KU10 and AGI generators,
closing's iXBRL preflight), so every case is needs_stub; the fixtures are the TS's, in the camelCase shape the
generators read, for the owners to adapt to their ported signatures.
"""

import re
from typing import Any

import pytest

AB_10 = "5560125790"
AB_KU_12 = "165560125790"

EQUIVALENT_FORMS = ["5560125790", "556012-5790", "556012 5790", "165560125790"]
TEN_DIGIT_FORMS = ["5560125790", "556012-5790", "556012 5790"]

STUBS = pytest.mark.needs_stub(
  ", ".join(
    [
      "api.skatteverket.service.format_redovisare",
      "api.salary.service.generate_ku10_xml",
      "api.salary.service.generate_agi_xml",
      "api.closing.service.run_preflight_checks",
    ]
  )
)


def ku10_company(org_number: str) -> dict[str, Any]:
  return {
    "orgNumber": org_number,
    "companyName": "Testbolaget AB",
    "year": 2025,
    "contactName": "Test Testsson",
    "contactPhone": "0700000000",
    "contactEmail": "test@example.com",
  }


def agi_company(org_number: str) -> dict[str, Any]:
  return {
    "orgNumber": org_number,
    "companyName": "Testbolaget AB",
    "periodYear": 2025,
    "periodMonth": 3,
    "contactName": "Test Testsson",
    "contactPhone": "0700000000",
    "contactEmail": "test@example.com",
  }


def ixbrl_input(org_number: str) -> dict[str, Any]:
  # Only the org-number rule (code 1035) is asserted; the rest lets the other preflight rules run.
  return {
    "company": {"name": "Testbolaget AB", "orgNumber": org_number},
    "period": {"start": "2025-01-01", "end": "2025-12-31"},
    "isFirstFiscalYear": False,
    "forvaltningsberattelse": {
      "allmantOmVerksamheten": "Bolaget bedriver konsultverksamhet.",
      "resultatdisposition": {"balanseratResultat": 0, "aretsResultat": 0, "summa": 0},
    },
    "faststallelseintyg": {
      "arsstammaDatum": "2026-05-15",
      "genereratDatum": "2026-05-20",
      "resultatdispositionDecision": "enligt_forslag",
      "resultatdispositionOutcome": "balanseras_i_ny_rakning",
      "signerFirstName": "Test",
      "signerLastName": "Testsson",
    },
    "underskrifter": {"dateringsdatum": "2026-05-10", "signers": [{"firstName": "Test", "lastName": "Testsson", "role": "Styrelseledamot"}]},
    "totals": {
      "aretsResultat": {"current": 0, "previous": 0},
      "egetKapitalSkulder": {"current": 0, "previous": 0},
      "tillgangar": {"current": 0, "previous": 0},
    },
    "rr": [],
    "br": [],
    "warnings": [],
  }


def _get(obj: Any, key: str) -> Any:
  return obj[key] if isinstance(obj, dict) else getattr(obj, key)


def ixbrl_rejects(org_number: str) -> bool:
  from api.closing.service import run_preflight_checks

  return any(_get(issue, "code") == "1035" for issue in _get(run_preflight_checks(ixbrl_input(org_number)), "issues"))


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


def ku10_xml(org_number: str) -> str:
  from api.salary.service import generate_ku10_xml

  return generate_ku10_xml(ku10_company(org_number), [])


def ku10_rejects(org_number: str) -> bool:
  try:
    ku10_xml(org_number)
  except Exception:
    return True
  return False


_ORGANISATIONSNUMMER = re.compile(r"<Organisationsnummer>([^<]*)</Organisationsnummer>")


@STUBS
class TestTheFourExportPathsAgree:
  @pytest.mark.parametrize("form", EQUIVALENT_FORMS)
  def test_accepts_every_equivalent_form_everywhere(self, form: str) -> None:
    assert not redovisare_rejects(form), "SRU redovisare conversion"
    assert not ixbrl_rejects(form), "årsredovisning preflight"
    assert not agi_rejects(form), "AGI generator"
    assert not ku10_rejects(form), "KU10 generator"

  def test_produces_the_same_redovisare_identity_from_every_equivalent_form(self) -> None:
    from api.skatteverket.service import format_redovisare

    identities = [format_redovisare(form, "aktiebolag") for form in EQUIVALENT_FORMS]
    assert len(set(identities)) == 1, identities
    assert identities[0] == "165560125790"

  def test_emits_the_schema_required_12_digit_identity_into_the_ku10_file(self) -> None:
    for form in TEN_DIGIT_FORMS:
      match = _ORGANISATIONSNUMMER.search(ku10_xml(form))
      assert match is not None, f"input form {form}: no <Organisationsnummer> in output"
      assert match.group(1) == AB_KU_12, f"input form {form}"

  def test_keeps_a_stored_12_digit_ku_organisation_identity_unchanged(self) -> None:
    match = _ORGANISATIONSNUMMER.search(ku10_xml("165560125790"))
    assert match is not None and match.group(1) == AB_KU_12

  @pytest.mark.parametrize("bad", ["5560125790x", "55601"], ids=["stray characters", "too short"])
  def test_rejects_on_every_path_that_validates(self, bad: str) -> None:
    assert redovisare_rejects(bad), "SRU redovisare conversion"
    assert ixbrl_rejects(bad), "årsredovisning preflight"
    assert agi_rejects(bad), "AGI generator"
    assert ku10_rejects(bad), "KU10 generator"

  def test_surfaces_a_bad_check_digit_without_blocking_the_filing(self) -> None:
    from api.closing.service import run_preflight_checks

    bad_check_digit = "5560125791"
    result = run_preflight_checks(ixbrl_input(bad_check_digit))
    org_issues = [issue for issue in _get(result, "issues") if _get(issue, "code") == "1035"]
    assert len(org_issues) == 1
    # Warn, not error: surfaced to the user, but Skicka in is not blocked on an unverified domain assumption.
    assert _get(org_issues[0], "severity") == "warn"
    assert not any(_get(issue, "code") == "1035" for issue in _get(result, "errors"))
    # Export-time conversion stays permissive by design.
    assert not redovisare_rejects(bad_check_digit), "SRU redovisare conversion"

  def test_the_canonical_form_is_what_the_display_helper_round_trips_to(self) -> None:
    from api.skatteverket.service import format_redovisare

    assert format_redovisare(AB_10, "aktiebolag") == "165560125790"
