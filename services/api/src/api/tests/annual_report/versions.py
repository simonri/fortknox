"""A canonical årsredovisning to freeze (the model of src/lib/bokslut/arsredovisning/__tests__/version-service.test.ts, complete
enough to finalize), and the versions, signer slots and BankID requests a test starts from."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from api.annual_report.ixbrl.k2_mapper import map_trial_balances_to_k2
from api.annual_report.statement_rows import build_br_rows, build_rr_rows
from api.annual_report.trial_balance import TrialBalancePair
from api.models.closing import AnnualReportProfile, AnnualReportVersion, ArsredovisningSignatureRequest
from api.models.corporate import SigningRequest, SigningRequestSigner
from api.tests.annual_report.report_company import closing_row
from api.tests.fixtures.pg import Seeded, insert_document
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

LOCKED = datetime(2026, 3, 1, 8, tzinfo=UTC)
SIGNED = datetime(2026, 3, 1, 9, tzinfo=UTC)
ROSTER_CONFIRMED = datetime(2026, 2, 27, 8, 30, 15, 123456, tzinfo=UTC)


def canonical_model(
  company_id: UUID | None = None, fiscal_period_id: UUID | None = None, *, signed_at: str | None = None, stage: str = "signing", ok: bool = True
) -> Any:
  """A closed K2 year with a result of 20 kr."""
  company, period = str(company_id or uuid4()), str(fiscal_period_id or uuid4())
  full = [
    closing_row("1930", "Bank", 100, 0),
    closing_row("2081", "Share capital", 0, 80),
    closing_row("2099", "Current result", 0, 20),
    closing_row("3010", "Revenue", 20, 20),
  ]
  pre_closing = [closing_row("1930", "Bank", 100, 0), closing_row("2081", "Share capital", 0, 80), closing_row("3010", "Revenue", 0, 20)]
  mapping = map_trial_balances_to_k2(TrialBalancePair(full, pre_closing), None)
  balance_rows = build_br_rows(mapping)
  eligibility = {"digital_filing_eligible": True, "digital_issues": []}
  return {
    "schema_version": "1.0",
    "generated_at": "2026-07-21T10:00:00Z",
    "company_id": company,
    "fiscal_period_id": period,
    "entity_type": "aktiebolag",
    "report": {
      "company": {"entity_type": "aktiebolag"},
      "fiscal_period": {"id": period},
      "accounting_framework": "k2",
      "signatures": [{"role": "Styrelseledamot", "name": "Anna Andersson", "signed_at": signed_at}],
      "resultatrakning": build_rr_rows(mapping),
      "balansrakning": {
        "assets": balance_rows.assets,
        "equity_liabilities": balance_rows.equity_liabilities,
        "total_assets": Decimal(100),
        "total_equity_liabilities": Decimal(100),
      },
      "forvaltningsberattelse": {"resultatdisposition_amounts": {"current_year_result": Decimal(20), "total": Decimal(20)}, "proposed_dividend": None},
    },
    "profile": {
      "company_id": company,
      "fiscal_period_id": period,
      "reporting_currency": "SEK",
      "signer_roster_confirmed_at": "2026-02-27T08:30:15.123456Z",
    },
    "disclosures": {},
    "eligibility": eligibility,
    "validation": {"ok": ok, "stage": stage, "error_count": 0 if ok else 1, "warning_count": 0, "issues": []},
    "ixbrl": {
      "entry_point_id": "k2-ab-risbs-2024-09-12",
      "rr": mapping.rr,
      "br": mapping.br,
      "totals": mapping.totals,
      "underskrifter": {
        "dateringsdatum": signed_at,
        "signers": [{"first_name": "Anna", "last_name": "Andersson", "role": "Styrelseledamot", "signed_date": signed_at}],
      },
      "faststallelseintyg": {
        "signer_first_name": "Anna",
        "signer_last_name": "Andersson",
        "signer_role": "Styrelseledamot",
        "genererat_datum": "2026-07-21",
      },
    },
  }


@dataclass
class ReportVersions:
  """The versions of a company's räkenskapsår."""

  session: AsyncSession
  seeded: Seeded

  @property
  def owner(self) -> dict[str, UUID]:
    return {"company_id": self.seeded.company_id, "user_id": self.seeded.user_id, "fiscal_period_id": self.seeded.fiscal_period_id}

  def model(self, **options: Any) -> Any:
    return canonical_model(self.seeded.company_id, self.seeded.fiscal_period_id, **options)

  async def add(self, version_id: UUID | None = None, *, number: int = 1, status: str = "ready_for_signature", finalized_at: datetime = LOCKED) -> UUID:
    version = AnnualReportVersion(
      id=version_id or uuid4(),
      **self.owner,
      version_number=number,
      schema_version="1.0",
      framework="k2",
      status=status,
      report_data={},
      content_hash=f"{number:064}",
      finalized_at=None if status == "draft" else finalized_at,
    )
    self.session.add(version)
    await self.session.flush()
    return version.id

  async def slot(
    self,
    version_id: UUID | None,
    role: str = "Styrelseledamot",
    name: str = "Anna Andersson",
    *,
    slot_id: UUID | None = None,
    signed: str | None = None,
    **fields: Any,
  ) -> UUID:
    """A signer slot, pending or already signed with the method `signed`."""
    evidence = {"status": "signed", "signed_at": SIGNED, "signing_method": signed, "evidence_reference": "archive:1", "evidence_recorded_at": SIGNED}
    if signed == "bankid":
      evidence["bankid_signature_data"] = {"signing_signer_id": str(uuid4()), "signing_request_id": str(uuid4())}
    slot = ArsredovisningSignatureRequest(
      id=slot_id or uuid4(), **self.owner, annual_report_version_id=version_id, role=role, signer_name=name, **(evidence if signed else {}), **fields
    )
    self.session.add(slot)
    await self.session.flush()
    return slot.id

  async def bankid_request(self, version_id: UUID, *slot_ids: UUID, expires_in_days: int = 30) -> UUID:
    """An open BankID request that covers the slots."""
    expires_at = datetime.now(UTC) + timedelta(days=expires_in_days)
    request = SigningRequest(
      company_id=self.seeded.company_id,
      created_by=self.seeded.user_id,
      created_via="app",
      document_id=await insert_document(self.session, self.seeded, None),
      document_sha256="a" * 64,
      title="Årsredovisning 2025",
      annual_report_version_id=version_id,
      created_at=expires_at - timedelta(days=30),
      expires_at=expires_at,
    )
    self.session.add(request)
    await self.session.flush()
    for position, slot_id in enumerate(slot_ids, start=1):
      self.session.add(
        SigningRequestSigner(
          company_id=self.seeded.company_id,
          signing_request_id=request.id,
          position=position,
          name="Anna Andersson",
          annual_report_signature_id=slot_id,
          token_hash=uuid4().hex * 2,
        )
      )
    await self.session.flush()
    return request.id

  async def confirm_roster(self, **answers: Any) -> None:
    """After the last change to the slots: the database clears the confirmation on every change."""
    values = {"signer_roster_confirmed_at": ROSTER_CONFIRMED, **answers}
    self.session.add(AnnualReportProfile(**self.owner, **values))
    await self.session.flush()

  async def slots(self) -> list[Any]:
    self.session.expire_all()
    return list(
      await self.session.execute(
        text("""
          SELECT version.version_number, slot.role, slot.signer_name, slot.status, slot.signing_method, slot.pateckning_opinion, slot.pateckning_firm_name
          FROM arsredovisning_signature_requests slot LEFT JOIN annual_report_versions version ON version.id = slot.annual_report_version_id
          WHERE slot.company_id = :c ORDER BY version.version_number, slot.role, slot.signer_name
        """),
        {"c": self.seeded.company_id},
      )
    )
