"""What a user can do to an årsredovisning before it is filed (src/lib/bokslut/arsredovisning/workflow-service.ts), against
Postgres: the dry runs the MCP staging previews, the merges and the pinned content hash. What the dashboard's doors answer is in
tests/bookkeeping/test_arsredovisning_routes.py."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.annual_report.version_service import annual_report_content_hash
from api.annual_report.workflow_service import list_arsredovisning_signatories
from api.bookkeeping.fiscal_year_service import OperationContext
from api.closing import service as closing
from api.common.port_stub import PortStub
from api.common.zod import parse
from api.models.closing import AnnualReportVersion
from api.tests.annual_report.versions import ReportVersions
from api.tests.fixtures.pg import insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

POST = "MaskinerAndraTekniskaAnlaggningar"


class Workflow(ReportVersions):
  """The operations as a door calls them; `built` are the options of each model build."""

  def __init__(self, reported: ReportVersions, monkeypatch: pytest.MonkeyPatch) -> None:
    super().__init__(reported.session, reported.seeded)
    self.ctx = OperationContext(session=self.session, company_id=self.seeded.company_id, user_id=self.seeded.user_id, log=structlog.get_logger())
    self.period, self.report, self.built, self.leases = str(self.seeded.fiscal_period_id), self.model(), list[Any](), list[str]()

    async def build(_session: Any, _company_id: UUID, _fiscal_period_id: str, **options: Any) -> Any:
      self.built.append(options)
      return self.report

    async def lease(_session: Any, _company_id: Any, purpose: str, read: Any) -> Any:
      self.leases.append(purpose)
      return await read()

    monkeypatch.setattr(closing, "build_canonical_annual_report", build)
    monkeypatch.setattr("api.sie.service.with_sie_period_read", lease)

  async def narrative(self, *, dry_run: bool = False, **fields: Any) -> Any:
    return await closing.update_arsredovisning_narrative(self.ctx, self.period, parse(closing.narrative_update_schema(), fields), dry_run=dry_run)

  async def compliance(self, *, dry_run: bool = False, **answers: Any) -> Any:
    return await closing.update_arsredovisning_compliance(self.ctx, self.period, parse(closing.compliance_update_schema(), answers), dry_run=dry_run)

  async def version(self, action: str = "finalize", *, dry_run: bool = False, expected: str | None = None, **body: Any) -> Any:
    given = parse(closing.version_create_schema(), {"action": action, **body})
    return await closing.create_arsredovisning_version(self.ctx, self.period, given, dry_run=dry_run, expected_content_hash=expected)

  async def rows(self, table: str) -> int:
    return await self.session.scalar(text(f"SELECT count(*) FROM {table} WHERE company_id = :c"), {"c": self.seeded.company_id}) or 0


@pytest_asyncio.fixture
async def workflow(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Workflow:
  return Workflow(ReportVersions(session, await seed_company(session)), monkeypatch)


class TestNarrative:
  async def test_the_dry_run_states_the_changes_and_writes_nothing(self, workflow: Workflow) -> None:
    outcome = await workflow.narrative(dry_run=True, description="Ny text.", proposed_dividend=100.005)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert outcome.preview == {
      "fiscal_period_id": workflow.period,
      "fields": ["description", "proposed_dividend"],
      "changes": {"description": "Ny text.", "proposed_dividend": 100.01},
      "clears_narrative_confirmation": True,
    }
    assert await workflow.rows("arsredovisning_narratives") == 0

  async def test_a_save_clears_the_narrative_confirmation_alone(self, workflow: Workflow) -> None:
    await workflow.confirm_roster(narrative_confirmed_at=datetime(2026, 2, 1, tzinfo=UTC))
    assert (await workflow.narrative(description="Ny text.")).ok
    row = await workflow.session.execute(text("SELECT narrative_confirmed_at, signer_roster_confirmed_at IS NOT NULL FROM annual_report_profiles"))
    assert row.one()._tuple() == (None, True)

  async def test_the_keyed_fields_merge_and_null_removes_one(self, workflow: Workflow) -> None:
    entry = str(await insert_posted_journal_entry(workflow.session, workflow.seeded, voucher_number=1))
    await workflow.narrative(
      disclosure_answers={"pr.goodwill": {"applies": True, "text": "Tio år."}, "pr.varulager": {"choice": "fifo"}},
      equity_movement_overrides={entry: "rattelse_av_fel"},
    )
    outcome = await workflow.narrative(disclosure_answers={"pr.goodwill": None, "pr.bidrag": {"applies": False}})
    assert outcome.data["disclosure_answers"] == {"pr.varulager": {"choice": "fifo"}, "pr.bidrag": {"applies": False}}
    assert outcome.data["equity_movement_overrides"] == {entry: "rattelse_av_fel"}

  async def test_the_stated_note_rows_merge_per_row(self, workflow: Workflow) -> None:
    await workflow.narrative(fixed_asset_note_rows={POST: {"cost.omrakningsdifferenser": 100, "impairment.fusion": 5}})
    outcome = await workflow.narrative(fixed_asset_note_rows={POST: {"cost.omrakningsdifferenser": -7, "impairment.fusion": None}})
    assert outcome.data["fixed_asset_note_rows"] == {POST: {"cost.omrakningsdifferenser": -7}}

  async def test_a_k3_year_takes_no_rows_of_the_k2_note_but_may_clear_them(self, workflow: Workflow) -> None:
    await workflow.session.execute(text("UPDATE companies SET entity_type = 'aktiebolag' WHERE id = :c"), {"c": workflow.seeded.company_id})
    await workflow.session.execute(
      text("""
        INSERT INTO fiscal_period_frameworks (company_id, fiscal_period_id, framework, source, decided_at) VALUES (:c, :p, 'k3', 'election', now())
        ON CONFLICT (fiscal_period_id) DO UPDATE SET framework = 'k3', source = 'election', decided_at = now()
      """),
      {"c": workflow.seeded.company_id, "p": workflow.seeded.fiscal_period_id},
    )
    refused = await workflow.narrative(fixed_asset_note_rows={POST: {"cost.omrakningsdifferenser": 100}})
    assert (refused.ok, refused.code, refused.details) == (False, "VALIDATION_ERROR", {"field": "fixed_asset_note_rows", "reason": "k2_only"})
    assert "enligt K3" in refused.message_sv
    assert "under K3" in refused.message_en
    assert await workflow.rows("arsredovisning_narratives") == 0
    assert (await workflow.narrative(fixed_asset_note_rows={POST: None})).ok

  async def test_a_merge_that_never_lands_is_a_conflict(self, workflow: Workflow, monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*_args: Any) -> None:
      return None

    monkeypatch.setattr("api.annual_report.workflow_service.save_merged_narrative", never)
    outcome = await workflow.narrative(disclosure_answers={"pr.goodwill": {"applies": True}})
    assert (outcome.ok, outcome.code) == (False, "CONFLICT")


class TestCompliance:
  async def test_the_dry_run_states_the_changes_and_writes_nothing(self, workflow: Workflow) -> None:
    outcome = await workflow.compliance(dry_run=True, is_parent_company=False, building_revenue_share_pct=33.33)
    assert outcome.preview == {
      "fiscal_period_id": workflow.period,
      "fields": ["is_parent_company", "building_revenue_share_pct"],
      "changes": {"is_parent_company": False, "building_revenue_share_pct": 33.33},
      "clears": ["parent_group_size", "prepares_consolidated_accounts"],
    }
    assert "clears" not in (await workflow.compliance(dry_run=True, is_parent_company=True)).preview
    assert (await workflow.rows("annual_report_profiles"), workflow.built) == (0, [])

  async def test_answers_what_the_report_now_says(self, workflow: Workflow) -> None:
    workflow.report["report"]["forvaltningsberattelse"]["proposed_dividend"] = Decimal("5.50")
    data = (await workflow.compliance(narrative_confirmed=True)).data
    assert set(data) == {"profile", "disclosures", "eligibility", "validation", "capabilities", "report_summary"}
    assert data["report_summary"] == {"proposed_dividend": 5.5, "distributable_equity": 20}
    assert workflow.built == [{"stage": "draft", "include_ixbrl": False}]


class TestVersion:
  async def test_the_dry_run_states_what_would_be_frozen_without_the_lease(self, workflow: Workflow) -> None:
    outcome = await workflow.version(dry_run=True, certificate_signer={"first_name": "Anna", "last_name": "Andersson", "role": "VD"})
    assert outcome.preview == {
      "fiscal_period_id": workflow.period,
      "action": "finalize",
      "status_after": "ready_for_signature",
      "framework": "k2",
      "content_hash": annual_report_content_hash(workflow.report),
      "validation": {"stage": "signing", "ok": True, "error_count": 0, "warning_count": 0},
      "digital_filing_eligible": True,
      "signer_count": 1,
      "certificate_signer_role": "VD",
    }
    assert (workflow.leases, await workflow.rows("annual_report_versions")) == ([], 0)

  async def test_a_report_that_is_no_longer_the_reviewed_one_is_not_frozen(self, workflow: Workflow) -> None:
    reviewed = (await workflow.version("snapshot", dry_run=True)).preview["content_hash"]
    workflow.report["report"]["signatures"][0]["name"] = "Bertil Andersson"
    refused = await workflow.version("snapshot", expected=reviewed)
    assert (refused.ok, refused.code) == (False, "ARSREDOVISNING_CONTENT_CHANGED")
    assert refused.details == {"expected_content_hash": reviewed, "content_hash": annual_report_content_hash(workflow.report)}
    assert await workflow.rows("annual_report_versions") == 0
    frozen = await workflow.version("snapshot", expected=refused.details["content_hash"])
    assert (frozen.ok, frozen.created, frozen.data["status"]) == (True, True, "draft")

  async def test_a_draft_may_have_validation_errors_a_final_version_not(self, workflow: Workflow) -> None:
    workflow.report = workflow.model(ok=False)
    assert (await workflow.version("snapshot")).ok
    refused = await workflow.version()
    assert (refused.code, refused.details["error_count"]) == ("ARSREDOVISNING_INCOMPLETE", 1)

  async def test_a_new_lock_cancels_the_open_bankid_signing_of_the_version_before(self, workflow: Workflow) -> None:
    previous = await workflow.add()
    request = await workflow.bankid_request(previous, await workflow.slot(previous))
    await workflow.confirm_roster()
    await workflow.version("snapshot")
    status = text("SELECT status, cancelled_at IS NOT NULL FROM signing_requests WHERE id = :id")
    assert (await workflow.session.execute(status, {"id": request})).one()._tuple() == ("open", False)
    created = await workflow.version()
    assert created.ok, created.error
    assert (await workflow.session.execute(status, {"id": request})).one()._tuple() == ("cancelled", True)

  async def test_the_version_stands_when_the_signing_cannot_be_cancelled(self, workflow: Workflow, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused(*_args: Any) -> None:
      raise DBAPIError("UPDATE signing_requests", {}, Exception("refused"))

    monkeypatch.setattr("api.annual_report.workflow_service.cancel_signing_for_superseded_versions", refused)
    await workflow.slot(None)
    await workflow.confirm_roster()
    assert (await workflow.version()).data["status"] == "ready_for_signature"

  async def test_an_unported_part_is_no_outcome(self, workflow: Workflow, monkeypatch: pytest.MonkeyPatch) -> None:
    async def stub(*_args: Any) -> None:
      raise PortStub("lease")

    monkeypatch.setattr("api.sie.service.with_sie_period_read", stub)
    with pytest.raises(PortStub):
      await workflow.version()


class TestSignatories:
  async def test_the_dry_run_of_an_addition_writes_nothing_and_a_taken_slot_is_refused_already_then(self, workflow: Workflow) -> None:
    signer = {"role": "VD", "signer_name": "Karin Olsson"}

    async def add(*, dry_run: bool) -> Any:
      return await closing.add_arsredovisning_signatory(workflow.ctx, workflow.period, signer, dry_run=dry_run)

    assert (await add(dry_run=True)).preview == {"fiscal_period_id": workflow.period, **signer, "clears_signer_roster_confirmation": True}
    assert await workflow.rows("arsredovisning_signature_requests") == 0
    created = await add(dry_run=False)
    assert (created.created, created.data["status"], created.data["annual_report_version_id"]) == (True, "pending", None)
    assert (await add(dry_run=True)).code == "ARSREDOVISNING_SIGNER_ALREADY_EXISTS"
    listed = await list_arsredovisning_signatories(workflow.ctx, workflow.period)
    assert [slot["id"] for slot in listed.data] == [created.data["id"]]

  async def test_the_dry_run_of_a_removal_answers_as_the_removal_would(self, workflow: Workflow) -> None:
    unbound, bound = await workflow.slot(None), await workflow.slot(await workflow.add())

    async def remove(slot: UUID, *, dry_run: bool) -> Any:
      return await closing.remove_arsredovisning_signatory(workflow.ctx, workflow.period, str(slot), dry_run=dry_run)

    for dry_run in (True, False):
      assert (await remove(bound, dry_run=dry_run)).code == "ARSREDOVISNING_SIGNER_ROSTER_LOCKED"
    assert (await remove(unbound, dry_run=True)).preview["signature_id"] == str(unbound)
    assert (await remove(unbound, dry_run=False)).data == {"signature_id": str(unbound), "deleted": True}
    assert (await remove(unbound, dry_run=True)).code == "ARSREDOVISNING_SIGNER_ROSTER_LOCKED"

  async def test_another_companys_period_is_not_found_by_any_door(self, workflow: Workflow) -> None:
    other = await seed_company(workflow.session)
    workflow.period = str(other.fiscal_period_id)
    signer = {"role": "VD", "signer_name": "Karin Olsson"}
    for outcome in (
      await workflow.narrative(description="x"),
      await workflow.compliance(is_parent_company=False),
      await workflow.version(),
      await list_arsredovisning_signatories(workflow.ctx, workflow.period),
      await closing.add_arsredovisning_signatory(workflow.ctx, workflow.period, signer, dry_run=False),
    ):
      assert (outcome.ok, outcome.code) == (False, "PERIOD_NOT_FOUND")
    assert workflow.built == []


class TestSignatures:
  async def _record(self, workflow: Workflow, slot: UUID, body: dict[str, Any], *, dry_run: bool = True) -> Any:
    given = parse(closing.signature_transition_schema(), body)
    return await closing.record_arsredovisning_signature(workflow.ctx, workflow.period, str(slot), given, dry_run=dry_run)

  @staticmethod
  def _signed(version: UUID, **fields: Any) -> dict[str, Any]:
    paper = {"status": "signed", "signing_method": "paper_original", "evidence_reference": "archive:A-1", "signed_at": "2026-03-01T10:00:00.000Z"}
    return {**paper, "annual_report_version_id": str(version), **fields}

  async def test_the_dry_run_states_the_evidence_and_the_pateckning(self, workflow: Workflow) -> None:
    version = await workflow.add()
    await workflow.slot(version, signed="paper_original")
    revisor = await workflow.slot(version, "Godkänd revisor", "Rut Revisor")
    await workflow.confirm_roster(auditor_opinion="modified", auditor_firm_name=None)
    outcome = await self._record(workflow, revisor, self._signed(version))
    assert outcome.preview == {
      "signature_id": str(revisor),
      "fiscal_period_id": workflow.period,
      "status_after": "signed",
      **{name: value for name, value in self._signed(version).items() if name != "status"},
      "pateckning_opinion": "modified",
      "pateckning_firm_name": None,
    }
    assert [slot.status for slot in await workflow.slots()] == ["pending", "signed"]

  async def test_a_signature_is_dated_now_unless_told(self, workflow: Workflow) -> None:
    version = await workflow.add()
    slot = await workflow.slot(version)
    body = self._signed(version)
    del body["signed_at"]
    before = datetime.now(UTC)
    outcome = await self._record(workflow, slot, body, dry_run=False)
    assert outcome.ok, outcome.error
    assert datetime.fromisoformat(outcome.data["signed_at"]) >= before.replace(microsecond=before.microsecond // 1000 * 1000)
    # Its last signature: the version is signed.
    workflow.session.expire_all()
    signed = await workflow.session.get(AnnualReportVersion, version)
    assert signed
    assert signed.status == "signed"

  async def test_the_same_day_as_the_lock_counts_in_swedish_time(self, workflow: Workflow) -> None:
    # Locked 1 March 23:30 UTC, which is 2 March in Sweden.
    version = await workflow.add(finalized_at=datetime(2026, 3, 1, 23, 30, tzinfo=UTC))
    slot = await workflow.slot(version)
    assert (await self._record(workflow, slot, self._signed(version, signed_at="2026-03-01T22:59:00Z"))).code == "ARSREDOVISNING_SIGNATURE_DATE_INVALID"
    assert (await self._record(workflow, slot, self._signed(version, signed_at="2026-03-01T23:00:00Z"))).ok

  async def test_a_slot_signs_only_the_version_it_is_bound_to(self, workflow: Workflow) -> None:
    first, second = await workflow.add(number=1), await workflow.add(number=2)
    slot = await workflow.slot(first)
    assert (await self._record(workflow, slot, self._signed(second))).code == "SIGNATURE_INVALID_TRANSITION"
    assert (await self._record(workflow, uuid4(), self._signed(second))).code == "SIGNATURE_INVALID_TRANSITION"

  async def test_a_pending_slot_is_declined_once(self, workflow: Workflow) -> None:
    slot = await workflow.slot(await workflow.add())
    declined = {"status": "declined"}
    assert (await self._record(workflow, slot, declined)).preview == {
      "signature_id": str(slot),
      "fiscal_period_id": workflow.period,
      "status_after": "declined",
    }
    assert (await self._record(workflow, slot, declined, dry_run=False)).data["status"] == "declined"
    for dry_run in (True, False):
      assert (await self._record(workflow, slot, declined, dry_run=dry_run)).code == "SIGNATURE_INVALID_TRANSITION"
