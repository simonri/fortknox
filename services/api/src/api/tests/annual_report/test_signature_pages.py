"""src/lib/bokslut/arsredovisning/__tests__/signature-pages.test.ts (crm#1171, crm#1172): a draft explains the Underskrifter and
Fastställelseintyg pages, only a version locked for signature keeps the lines to fill in by hand. Read from the text the
rendered file carries. The last test is signature-evidence.test.ts's: the archive reference the web builds
(apps/web/src/lib/bokslut/arsredovisning/signature-evidence.ts) is one the signature route takes."""

from typing import Any

import pytest
from api.annual_report.schemas import SignatureSignedSchema, VersionCreateSchema
from api.annual_report.signature_pages import CERTIFICATE_SIGNER, draft_certificate_note, pdf_mode_for_version_status, signature_date
from api.annual_report.workflow_schemas import BOARD_SIGNER_ROLES
from api.tests.annual_report.report_data import Row, disposition, pdf_pages, report, row
from pydantic import ValidationError

SIGNERS = [
  {"role": "Styrelseledamot", "name": "Anna Andersson", "signed_at": "2026-03-02T11:00:00.000Z"},
  {"role": "VD", "name": "Bo Bengtsson", "signed_at": None},
]


def make_data(framework: str = "k2", *, entity_type: str = "aktiebolag", signatures: list[Any] | None = None, **management: Any) -> Row:
  data = report(
    framework,
    management={
      "flerarsoversikt": [{"year": "2025", "net_revenue": 100_000, "result_after_financial": 10_000, "soliditet_pct": 50}],
      "egen_kapital_changes": [{"label": "Summa eget kapital", "amount": 35_000}],
      "resultatdisposition_amounts": disposition(current_year_result=10_000, total=10_000, carried_forward=10_000),
      **management,
    },
    income=[row("Årets resultat", 10_000, is_total=True)],
    assets=[row("Summa tillgångar", 35_000, is_total=True)],
    equity_liabilities=[row("Summa eget kapital och skulder", 35_000, is_total=True)],
    notes=[("Redovisnings- och värderingsprinciper", "Enligt BFNAR 2016:10.")],
  )
  data["company"]["entity_type"] = entity_type
  data["signatures"] = signatures or []
  return data


def page(pages: list[str], marker: str) -> str:
  found = [text for text in pages if marker in text]
  assert found, marker
  return "\n".join(found)


class TestPdfModeForVersionStatus:
  @pytest.mark.parametrize("status", [None, "draft", "superseded"])
  def test_renders_the_live_preview_versionsutkast_and_replaced_versions_as_drafts(self, status: str | None) -> None:
    assert pdf_mode_for_version_status(status) == "draft"

  @pytest.mark.parametrize("status", ["ready_for_signature", "signed", "filed", "registered"])
  def test_renders_a_version_locked_for_signature_and_every_later_state_for_signing(self, status: str) -> None:
    assert pdf_mode_for_version_status(status) == "signing"


class TestSignatureDate:
  def test_prints_the_calendar_date_of_a_signature(self) -> None:
    assert signature_date("2026-03-02T11:00:00.000Z") == "2026-03-02"
    assert signature_date(None) is None

  def test_reads_the_swedish_day_from_the_instant_not_the_utc_string(self) -> None:
    # 00:02 in Stockholm on 23 October (summer time) is 22:02 UTC on the 22nd.
    assert signature_date("2026-10-22T22:02:16.001+00:00") == "2026-10-23"
    # 00:30 in Stockholm on 2 March (winter time) is 23:30 UTC on the 1st.
    assert signature_date("2026-03-01T23:30:00Z") == "2026-03-02"

  def test_passes_a_plain_date_through(self) -> None:
    assert signature_date("2026-03-02") == "2026-03-02"


class TestTheDraftRender:
  def test_k2_without_signers_or_agm_no_blank_lines_a_note_on_each_page_instead(self) -> None:
    pages = pdf_pages(make_data())
    text = "\n".join(pages)
    assert "____" not in text
    assert "(utkast)" in text

    signatures = page(pages, "Inga undertecknare")
    assert "Inga undertecknare är registrerade ännu." in signatures
    assert "ÅRL 2 kap. 7 §" in signatures

    certificate = page(pages, "Fastställelseintyget fylls i efter årsstämman")
    assert "Undertecknad" not in certificate
    assert "(närvarande vid" not in certificate

  def test_k2_with_registered_signers_and_a_recorded_agm_prints_what_is_known_still_no_blanks(self) -> None:
    pages = pdf_pages(make_data(signatures=SIGNERS, agm_date="2026-05-20", agm_disposition_outcome="proposal_approved"))
    assert "____" not in "\n".join(pages)
    signatures = page(pages, "Anna Andersson")
    assert "Bo Bengtsson" in signatures
    assert "Undertecknad 2026-03-02" in signatures
    certificate = page(pages, "den 2026-05-20")
    assert "beslutade att godkänna styrelsens förslag" in certificate
    # A draft is not the copy that is filed: no bestyrkande on it.
    assert "överensstämmer med originalet" not in certificate

  def test_an_ekonomisk_forening_is_told_about_the_foreningsstamma(self) -> None:
    page(pdf_pages(make_data(entity_type="ekonomisk_forening")), "Fastställelseintyget fylls i efter föreningsstämman")

  def test_k3_drafts_follow_the_same_rule(self) -> None:
    pages = pdf_pages(make_data("k3"))
    assert "____" not in "\n".join(pages)
    page(pages, "Inga undertecknare är registrerade ännu.")
    page(pages, "Fastställelseintyget fylls i efter årsstämman")


class TestTheSigningRender:
  def test_k2_keeps_the_lines_the_board_fills_in_by_hand_with_a_date_per_signer(self) -> None:
    pages = pdf_pages(make_data(signatures=SIGNERS), mode="signing")
    text = "\n".join(pages)
    assert "(utkast)" not in text
    assert "Utkast." not in text
    signatures = page(pages, "Anna Andersson")
    assert "Datum: 2026-03-02" in signatures
    assert "Datum: ____________" in signatures
    certificate = page(pages, "Undertecknad styrelseledamot eller verkställande direktör")
    # The meeting noun and "den" used to run together ("årsstämmaden").
    assert "årsstämma den ____________________" in certificate
    # The signature line names both roles that may sign the intyg.
    assert "Styrelseledamot eller verkställande direktör" in certificate
    # The paper copy is a bestyrkt kopia (ÅRL 8 kap. 3 § p. 1).
    assert "Jag intygar att denna kopia av årsredovisningen överensstämmer med originalet." in certificate

  def test_k3_keeps_them_too(self) -> None:
    pages = pdf_pages(make_data("k3", signatures=SIGNERS), mode="signing")
    assert "Datum: ____________" in page(pages, "Anna Andersson")
    assert "överensstämmer med originalet" in page(pages, "Undertecknad styrelseledamot eller verkställande direktör")


class TestWhoSignsTheFaststallelseintyg:
  """Product decision 2026-10-15: a board member or the verkställande direktör may sign it."""

  @staticmethod
  def _finalize(role: str) -> VersionCreateSchema:
    signer = {"first_name": "Anna", "last_name": "Andersson", "role": role}
    return VersionCreateSchema.model_validate({"action": "finalize", "certificate_signer": signer})

  def test_accepts_a_board_member_and_the_vd_as_certificate_signer(self) -> None:
    for role in ("Styrelseledamot", "Styrelseordförande", "VD", "Verkställande direktör"):
      assert self._finalize(role).certificate_signer.role == role
    assert {"Styrelseledamot", "VD", "Verkställande direktör"} <= set(BOARD_SIGNER_ROLES)

  # The revisor is in the roster for the påteckning, never for the intyg.
  @pytest.mark.parametrize("role", ["Revisor", "Auktoriserad revisor", "Godkänd revisor", "Huvudansvarig revisor", "Ekonomiansvarig"])
  def test_refuses_a_role_that_may_not_sign_it(self, role: str) -> None:
    with pytest.raises(ValidationError):
      self._finalize(role)

  def test_names_both_roles_in_the_pdf_text(self) -> None:
    assert CERTIFICATE_SIGNER == "styrelseledamot eller verkställande direktör"
    assert f"skrivs under av en {CERTIFICATE_SIGNER}" in draft_certificate_note("årsstämman")

  def test_k3_says_the_same(self) -> None:
    pages = pdf_pages(make_data("k3", signatures=SIGNERS), mode="signing")
    assert "Styrelseledamot eller verkställande direktör" in page(pages, "Undertecknad styrelseledamot eller verkställande direktör")


def test_the_signature_route_accepts_an_archive_document_as_evidence() -> None:
  reference = "document:7c1f2a9e-3b4d-4e5f-9a6b-1c2d3e4f5a6b"
  signed = SignatureSignedSchema.model_validate(
    {
      "status": "signed",
      "annual_report_version_id": "4e7d0c43-9f5e-4a8f-8a43-2f0c1f6f3e11",
      "signing_method": "paper_original",
      "evidence_reference": reference,
      "signed_at": "2027-03-05T10:00:00.000Z",
    }
  )
  assert signed.evidence_reference == reference
