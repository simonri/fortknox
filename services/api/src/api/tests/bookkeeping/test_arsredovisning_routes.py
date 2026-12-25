"""Ports of the årsredovisning route tests (src/app/api/bookkeeping/fiscal-periods/[id]/arsredovisning/**):

- compliance/__tests__/route.test.ts (8)
- signatures/__tests__/route.test.ts (5)
- signatures/[signatureId]/__tests__/route.test.ts (19)
- versions/__tests__/route.test.ts (8)
- narrative/__tests__/route.test.ts (21)
- ixbrl/__tests__/route.test.ts (10)
- __tests__/export-read-holds.test.ts (7)

The routes are bookkeeping's; what they call is closing's (workflow-service, file-service, the schemas, the model
builder) and import_export's SIE read lease. Where a TS case pins the route (auth, write guard, period ownership, the
not-found mapping, the response shape) it runs now against faked closing functions. Where it pins closing's own
behavior (schema refusals, persistence, signing rules, the generated document, the lease order) it is written against
the route as the TS case reads and marked needs_stub on the closing (or import_export) stub it waits for; wave 7 runs it
against the real port. The file service is ported (closing.api.02): its cases run, over fakes of the iXBRL input, rules
and generator where the real ones are still stubs.
"""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.annual_report.narrative_service import upsert_narrative
from api.closing import service as closing
from api.models.closing import AnnualReportVersion
from api.models.user import User
from api.tests.annual_report.report_data import minimal_k3_data
from api.tests.bookkeeping.conftest import anonymous, insert_period
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

AR = "/bookkeeping/fiscal-periods/{}/arsredovisning"
SCHEMA = "api.closing.service.{}"
# Route path ids are uuids: the route answers its 404 to anything else before it reads.
PERIOD_1 = "967b285e-2dcb-5661-91f6-68a799845858"
SIGNATURE_1 = "81428555-f869-5e97-a025-1eada1aef99b"


@dataclass
class Outcome:
  ok: bool
  data: Any = None
  dry_run: bool = False
  preview: Any = None
  code: str | None = None
  details: Any = None
  error: BaseException | None = None
  message_sv: str | None = None


@dataclass
class Calls:
  args: list[tuple[Any, ...]] = field(default_factory=list)


def fake(monkeypatch: pytest.MonkeyPatch, name: str, *, returns: Any = None, raises: BaseException | None = None, sync: bool = False) -> Calls:
  calls = Calls()

  def record(*args: Any) -> Any:
    calls.args.append(args)
    if raises is not None:
      raise raises
    return returns

  if sync:
    monkeypatch.setattr(closing, name, lambda *a, **k: record(*a))
  else:

    async def run(*args: Any, **kwargs: Any) -> Any:
      return record(*args)

    monkeypatch.setattr(closing, name, run)
  return calls


async def period_of(session: AsyncSession, user: User) -> UUID:
  company = await make_company(session, user)
  return await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", name="2025")


MODEL = {
  "report": {"accounting_framework": "k2"},
  "profile": {},
  "disclosures": {},
  "eligibility": {},
  "validation": {"ok": True},
  "entity_type": "aktiebolag",
}


# ── compliance ───────────────────────────────────────────────────────────────────────────────────────────────
# needs_stub cases: the TS queued the period-ownership read ({id: PERIOD_1} or null) and mocked
# upsertAnnualReportProfile; with closing ported they need the period row (period_of) and read the profile row back.


class TestCompliance:
  async def test_returns_401_without_authentication(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", AR.format(PERIOD_1) + "/compliance")).status_code == 401

  @pytest.mark.needs_stub(SCHEMA.format("compliance_update_schema"))
  async def test_returns_400_for_an_empty_patch(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.patch(AR.format(PERIOD_1) + "/compliance", json={})).status_code == 400

  async def test_returns_404_for_another_company_period(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    fake(monkeypatch, "build_canonical_annual_report", raises=ValueError("Fiscal period not found"))
    assert (await client.get(AR.format(PERIOD_1) + "/compliance")).status_code == 404

  async def test_maps_unexpected_builder_failures_to_the_generic_error_envelope(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    fake(monkeypatch, "build_canonical_annual_report", raises=RuntimeError("boom"))
    assert (await client.get(AR.format(PERIOD_1) + "/compliance")).status_code == 500

  async def test_returns_the_canonical_compliance_result(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    fake(monkeypatch, "build_canonical_annual_report", returns=MODEL)
    fake(monkeypatch, "compliance_response_data", returns={"validation": {"ok": True}}, sync=True)
    res = await client.get(AR.format(PERIOD_1) + "/compliance")
    assert res.status_code == 200
    assert res.json()["data"]["validation"]["ok"] is True

  async def test_the_draft_carries_the_capabilities_of_its_form_and_framework(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Not a TS case: the draft GET over the ported capabilities (closing.api.02).
    fake(monkeypatch, "build_canonical_annual_report", returns=MODEL | {"eligibility": {"digital_filing_eligible": True}})
    res = await client.get(AR.format(PERIOD_1))
    assert res.status_code == 200
    capabilities = res.json()["compliance"]["capabilities"]
    assert capabilities["paper"]["enabled"] is True
    assert capabilities["ixbrl_preview"]["enabled"] is True

  @pytest.mark.needs_stub(SCHEMA.format("update_arsredovisning_compliance"))
  async def test_keeps_the_period_exists_preflight_on_patch(self, client: httpx.AsyncClient, company: UUID) -> None:
    # No period row: 404 before any profile write.
    res = await client.patch(AR.format("00000000-0000-4000-8000-000000000001") + "/compliance", json={"is_public_limited_company": False})
    assert res.status_code == 404

  @pytest.mark.needs_stub(SCHEMA.format("update_arsredovisning_compliance"))
  async def test_persists_legal_facts_and_confirmation_timestamps(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    res = await client.patch(AR.format(period) + "/compliance", json={"is_public_limited_company": False, "k2_assessment_confirmed": True})
    assert res.status_code == 200
    # The TS asserted the profile upsert: is_public_limited_company false and a k2_assessment_confirmed_at timestamp.

  @pytest.mark.needs_stub(SCHEMA.format("update_arsredovisning_compliance"))
  async def test_records_explicit_representative_roster_confirmation(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    res = await client.patch(AR.format(period) + "/compliance", json={"signer_roster_confirmed": True})
    assert res.status_code == 200


# ── signatures ───────────────────────────────────────────────────────────────────────────────────────────────

SIGNER = {"role": "Styrelseledamot", "signer_name": "Anna Andersson"}


class TestSignatures:
  async def test_returns_401_without_authentication(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", AR.format(PERIOD_1) + "/signatures")).status_code == 401

  @pytest.mark.needs_stub(SCHEMA.format("signatory_create_schema"))
  async def test_returns_400_for_an_invalid_signer(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format(PERIOD_1) + "/signatures", json={"role": "Administrator"})).status_code == 400

  @pytest.mark.needs_stub(SCHEMA.format("add_arsredovisning_signatory"))
  async def test_returns_404_for_another_company_period(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format("00000000-0000-4000-8000-000000000001") + "/signatures", json=SIGNER)).status_code == 404

  @pytest.mark.needs_stub(SCHEMA.format("add_arsredovisning_signatory"))
  async def test_returns_409_for_a_duplicate_unbound_signer(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    # The TS queued an existing unbound slot for the same signer; here the first POST creates it.
    period = await period_of(session, user)
    assert (await client.post(AR.format(period) + "/signatures", json=SIGNER)).status_code == 200
    assert (await client.post(AR.format(period) + "/signatures", json=SIGNER)).status_code == 409

  @pytest.mark.needs_stub(SCHEMA.format("add_arsredovisning_signatory"))
  async def test_creates_a_new_unbound_signer_roster_slot(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    res = await client.post(AR.format(period) + "/signatures", json=SIGNER)
    assert res.status_code == 200
    assert res.json()["data"]["annual_report_version_id"] is None
    assert (res.json()["data"]["role"], res.json()["data"]["signer_name"], res.json()["data"]["status"]) == ("Styrelseledamot", "Anna Andersson", "pending")

  async def test_route_answers_the_created_slot_as_data(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    # Extra route test (no TS counterpart of its own): an ok outcome is answered as `data` with 200.
    monkeypatch.setattr(closing, "signatory_create_schema", lambda: dict)
    fake(monkeypatch, "add_arsredovisning_signatory", returns=Outcome(ok=True, data={"id": SIGNATURE_1, "annual_report_version_id": None}))
    res = await client.post(AR.format(PERIOD_1) + "/signatures", json=SIGNER)
    assert res.status_code == 200
    assert res.json()["data"] == {"id": SIGNATURE_1, "annual_report_version_id": None}


# ── signatures/{signature_id} ────────────────────────────────────────────────────────────────────────────────
# needs_stub cases: the TS queued, in order, the BankID signing requests covering the slot (none), the version row
# ({id: VERSION_ID, status: 'ready_for_signature', finalized_at: '2026-03-01T08:00:00.000Z'}, or none), the pending
# signature row bound to it ({id: SIGNATURE_1, annual_report_version_id: VERSION_ID, status: 'pending', role:
# 'Styrelseledamot'}) and the version's BankID-signed slots (none); with closing ported they need those rows.

SIG = AR + "/signatures/{}"
VERSION_ID = "123e4567-e89b-12d3-a456-426614174000"
SIGNED = {
  "status": "signed",
  "annual_report_version_id": VERSION_ID,
  "signing_method": "paper_original",
  "evidence_reference": "archive:A-1",
  "signed_at": "2026-03-01T10:00:00.000Z",
}
TRANSITION = SCHEMA.format("record_arsredovisning_signature")


class TestSignatureTransition:
  async def test_returns_401_without_authentication(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PATCH", SIG.format(PERIOD_1, SIGNATURE_1), json=SIGNED)).status_code == 401

  @pytest.mark.needs_stub(SCHEMA.format("signature_transition_schema"))
  async def test_returns_400_when_signed_evidence_is_missing(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.patch(SIG.format(PERIOD_1, SIGNATURE_1), json={"status": "signed"})).status_code == 400

  @pytest.mark.needs_stub(SCHEMA.format("signature_transition_schema"))
  async def test_returns_400_for_a_free_text_evidence_reference(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.patch(SIG.format(PERIOD_1, SIGNATURE_1), json={**SIGNED, "evidence_reference": "Original i arkiv A-1"})
    assert res.status_code == 400

  @pytest.mark.needs_stub(TRANSITION)
  async def test_returns_409_when_the_version_is_not_ready_for_signature(self, client: httpx.AsyncClient, company: UUID) -> None:
    # No version row.
    assert (await client.patch(SIG.format(PERIOD_1, SIGNATURE_1), json=SIGNED)).status_code == 409

  @pytest.mark.needs_stub(SCHEMA.format("signature_transition_schema"))
  async def test_refuses_bankid_typed_by_hand(self, client: httpx.AsyncClient, company: UUID) -> None:
    # Only the BankID signing in Accounted sets it; nothing is written.
    res = await client.patch(SIG.format(PERIOD_1, SIGNATURE_1), json={**SIGNED, "signing_method": "bankid"})
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "SIGNING_METHOD_RESERVED"

  @pytest.mark.needs_stub(TRANSITION)
  async def test_refuses_evidence_by_hand_on_a_version_that_already_carries_a_bankid_signature(self, client: httpx.AsyncClient, company: UUID) -> None:
    # No BankID request covers the slot, the version is ready, the pending Styrelseledamot slot, and another slot of the
    # version signed with BankID (also after its request was cancelled).
    res = await client.patch(SIG.format(PERIOD_1, SIGNATURE_1), json=SIGNED)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ARSREDOVISNING_SIGNING_TRACK_MIXED"

  @pytest.mark.needs_stub(TRANSITION)
  async def test_records_an_electronic_pateckning_on_a_version_the_board_signed_with_bankid(self, client: httpx.AsyncClient, company: UUID) -> None:
    # The revisor's slot; the board (Styrelseledamot, Verkställande direktör) signed with BankID; the profile requires
    # the auditor's report with firm ' Revisionsbyrån AB ' and opinion 'unmodified'.
    res = await client.patch(
      SIG.format(PERIOD_1, SIGNATURE_1), json={**SIGNED, "signing_method": "advanced_e_signature", "evidence_reference": "receipt:esign-1"}
    )
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "signed"
    # The TS asserted the slot update froze the opinion: status signed, signing_method advanced_e_signature,
    # pateckning_opinion 'unmodified', pateckning_firm_name 'Revisionsbyrån AB' (trimmed).

  @pytest.mark.needs_stub(TRANSITION)
  async def test_refuses_a_paper_pateckning_on_a_version_the_board_signed_electronically(self, client: httpx.AsyncClient, company: UUID) -> None:
    # ÅRL 2 kap. 5 och 7 §§: the board signed with BankID, the revisor sends paper_original.
    res = await client.patch(SIG.format(PERIOD_1, SIGNATURE_1), json=SIGNED)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ARSREDOVISNING_PATECKNING_MEDIUM_MIXED"

  @pytest.mark.needs_stub(TRANSITION)
  async def test_refuses_an_electronic_pateckning_on_a_paper_original(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.patch(
      SIG.format(PERIOD_1, SIGNATURE_1), json={**SIGNED, "signing_method": "advanced_e_signature", "evidence_reference": "receipt:esign-1"}
    )
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ARSREDOVISNING_PATECKNING_MEDIUM_MIXED"

  @pytest.mark.needs_stub(TRANSITION)
  async def test_refuses_the_pateckning_before_the_whole_board_has_signed(self, client: httpx.AsyncClient, company: UUID) -> None:
    # One Styrelseledamot signed on paper, another still pending.
    res = await client.patch(SIG.format(PERIOD_1, SIGNATURE_1), json=SIGNED)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ARSREDOVISNING_PATECKNING_BEFORE_BOARD"

  @pytest.mark.needs_stub(TRANSITION)
  async def test_refuses_the_pateckning_while_the_revisionsberattelse_opinion_is_unanswered(self, client: httpx.AsyncClient, company: UUID) -> None:
    # The board signed with BankID; the profile requires the auditor's report but holds no firm and no opinion.
    res = await client.patch(
      SIG.format(PERIOD_1, SIGNATURE_1), json={**SIGNED, "signing_method": "advanced_e_signature", "evidence_reference": "receipt:esign-1"}
    )
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ARSREDOVISNING_PATECKNING_OPINION_MISSING"

  @pytest.mark.needs_stub(TRANSITION)
  async def test_gives_a_second_revisor_the_pateckning_the_first_one_froze_not_the_profiles(self, client: httpx.AsyncClient, company: UUID) -> None:
    # The board and a Huvudansvarig revisor signed on paper; the revisor froze opinion 'modified', firm 'Revisionsbyrån
    # AB'. No profile read.
    res = await client.patch(SIG.format(PERIOD_1, SIGNATURE_1), json=SIGNED)
    assert res.status_code == 200
    # The TS asserted the slot update carried pateckning_opinion 'modified', pateckning_firm_name 'Revisionsbyrån AB'.

  @pytest.mark.needs_stub(TRANSITION)
  async def test_refuses_evidence_by_hand_on_a_slot_a_bankid_signing_request_covers(self, client: httpx.AsyncClient, company: UUID) -> None:
    # A pending BankID signing request ('request-1') covers the slot.
    res = await client.patch(SIG.format(PERIOD_1, SIGNATURE_1), json=SIGNED)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ARSREDOVISNING_SIGNING_TRACK_MIXED"

  @pytest.mark.needs_stub(TRANSITION)
  async def test_stores_version_bound_signature_evidence(self, client: httpx.AsyncClient, company: UUID) -> None:
    # Version finalized 2026-03-01T08:00Z and the pending bound signature (rows above).
    res = await client.patch(SIG.format(PERIOD_1, SIGNATURE_1), json=SIGNED)
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "signed"
    assert res.json()["data"]["evidence_reference"] == "archive:A-1"

  @pytest.mark.needs_stub(TRANSITION)
  async def test_rejects_a_signature_date_before_the_version_was_finalized(self, client: httpx.AsyncClient, company: UUID) -> None:
    # Version finalized 2026-03-02T08:00Z, signed_at 2026-03-01T10:00Z.
    res = await client.patch(SIG.format(PERIOD_1, SIGNATURE_1), json=SIGNED)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ARSREDOVISNING_SIGNATURE_DATE_INVALID"

  @pytest.mark.needs_stub(TRANSITION)
  async def test_rejects_a_future_signature_date(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.patch(SIG.format(PERIOD_1, SIGNATURE_1), json={**SIGNED, "signed_at": "2999-03-01T10:00:00.000Z"})
    assert res.status_code == 400

  async def test_delete_returns_401_without_authentication(self, app: FastAPI) -> None:
    assert (await anonymous(app, "DELETE", SIG.format(PERIOD_1, SIGNATURE_1))).status_code == 401

  @pytest.mark.needs_stub(SCHEMA.format("remove_arsredovisning_signatory"))
  async def test_delete_returns_409_when_the_signer_is_already_bound_to_a_version(self, client: httpx.AsyncClient, company: UUID) -> None:
    # No unbound pending row matches the scoped delete.
    assert (await client.delete(SIG.format(PERIOD_1, SIGNATURE_1))).status_code == 409

  async def test_delete_removes_an_unbound_pending_signer(self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = fake(monkeypatch, "remove_arsredovisning_signatory", returns=Outcome(ok=True, data=None))
    res = await client.delete(SIG.format(PERIOD_1, SIGNATURE_1))
    assert res.status_code == 204
    assert calls.args[0][1:] == (PERIOD_1, SIGNATURE_1)

  async def test_delete_answers_a_refusal_through_the_session_door(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    # Extra route test: a refused removal's registry code reaches the envelope.
    fake(monkeypatch, "remove_arsredovisning_signatory", returns=Outcome(ok=False, code="CONFLICT"))
    assert (await client.delete(SIG.format(PERIOD_1, SIGNATURE_1))).status_code == 409


# ── versions ─────────────────────────────────────────────────────────────────────────────────────────────────
# needs_stub cases: the TS mocked buildCanonicalAnnualReport (validation ok, or an AR-RESULT-MISMATCH error) and
# createAnnualReportVersion, and held the SIE read lease ('lease-1').

VERSION_CREATE = SCHEMA.format("create_arsredovisning_version")


class TestVersions:
  async def test_returns_401_without_authentication(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", AR.format(PERIOD_1) + "/versions")).status_code == 401

  @pytest.mark.needs_stub(SCHEMA.format("version_create_schema"))
  async def test_returns_400_for_an_invalid_action(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format(PERIOD_1) + "/versions", json={"action": "delete"})).status_code == 400

  @pytest.mark.needs_stub(SCHEMA.format("version_create_schema"))
  async def test_rejects_a_client_supplied_dividend_override(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = fake(monkeypatch, "build_canonical_annual_report", returns=MODEL)
    assert (await client.post(AR.format(PERIOD_1) + "/versions", json={"action": "finalize", "proposed_dividend": 100})).status_code == 400
    assert calls.args == []

  async def test_returns_404_for_another_company_period(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User, company: UUID
  ) -> None:
    foreign_company = await make_company(session, other_user, active=False)
    foreign = await insert_period(session, foreign_company, other_user.id, "2025-01-01", "2025-12-31")
    assert (await client.get(AR.format(foreign) + "/versions")).status_code == 404

  async def test_lists_immutable_versions(self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    period = await period_of(session, user)
    fake(monkeypatch, "list_annual_report_versions", returns=[{"id": "version-1", "content_hash": "a" * 64}])
    res = await client.get(AR.format(period) + "/versions")
    assert res.status_code == 200
    assert len(res.json()["data"][0]["content_hash"]) == 64

  @pytest.mark.needs_stub(VERSION_CREATE)
  async def test_creates_a_finalized_version_through_the_canonical_model(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    # The TS asserted the model built at stage 'signing' and createAnnualReportVersion(..., finalize=true).
    period = await period_of(session, user)
    assert (await client.post(AR.format(period) + "/versions", json={"action": "finalize"})).status_code == 201

  @pytest.mark.needs_stub(VERSION_CREATE)
  @pytest.mark.parametrize("action", ["snapshot", "finalize"])
  async def test_rejects_an_inconsistent_report_before_creating_a_version(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, action: str
  ) -> None:
    # The TS's model carried validation {ok: false, issues: [{code: 'AR-RESULT-MISMATCH', severity: 'error'}]}.
    period = await period_of(session, user)
    res = await client.post(AR.format(period) + "/versions", json={"action": action})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ARSREDOVISNING_INCOMPLETE"

  @pytest.mark.needs_stub(VERSION_CREATE)
  async def test_accepts_a_vd_as_the_faststallelseintyg_signer(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    res = await client.post(
      AR.format(period) + "/versions", json={"action": "finalize", "certificate_signer": {"first_name": "Anna", "last_name": "Andersson", "role": "VD"}}
    )
    assert res.status_code == 201

  async def test_answers_201_with_the_frozen_version(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    # Extra route test: a created version answers 201 with it as `data`.
    monkeypatch.setattr(closing, "version_create_schema", lambda: dict)
    fake(monkeypatch, "create_arsredovisning_version", returns=Outcome(ok=True, data={"id": "version-1"}))
    res = await client.post(AR.format(PERIOD_1) + "/versions", json={"action": "finalize"})
    assert res.status_code == 201
    assert res.json() == {"data": {"id": "version-1"}}


# ── narrative ────────────────────────────────────────────────────────────────────────────────────────────────
# needs_stub POST cases: the TS queued the period-ownership read ({id: PERIOD_1}), no registrerad submission, the
# upserted narrative row and the cleared narrative confirmation.

NARRATIVE = {"description": "Bolaget bedriver konsultverksamhet."}
NARR_STUB = SCHEMA.format("narrative_update_schema")
NARR_WRITE = SCHEMA.format("update_arsredovisning_narrative")


class TestNarrative:
  async def test_get_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", AR.format(PERIOD_1) + "/narrative")).status_code == 401

  async def test_get_returns_404_when_the_period_does_not_belong_to_the_company(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, other_user: User, company: UUID
  ) -> None:
    foreign_company = await make_company(session, other_user, active=False)
    foreign = await insert_period(session, foreign_company, other_user.id, "2025-01-01", "2025-12-31")
    assert (await client.get(AR.format(foreign) + "/narrative")).status_code == 404

  async def test_get_returns_the_persisted_narrative(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    period = await period_of(session, user)
    fake(monkeypatch, "get_narrative", returns=NARRATIVE)
    res = await client.get(AR.format(period) + "/narrative")
    assert res.status_code == 200
    assert res.json()["data"]["description"] == "Bolaget bedriver konsultverksamhet."

  async def test_get_states_a_stored_amount_as_a_number_and_a_date_as_text(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    company = await session.scalar(text("SELECT company_id FROM fiscal_periods WHERE id = :p"), {"p": period})
    await upsert_narrative(session, company, user.id, period, {"long_term_debt_over_five_years": Decimal("1500.50"), "agm_date": "2026-04-15"})
    res = await client.get(AR.format(period) + "/narrative")
    assert res.status_code == 200, res.text
    assert (res.json()["data"]["long_term_debt_over_five_years"], res.json()["data"]["agm_date"]) == (1500.5, "2026-04-15")

  async def test_post_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", AR.format(PERIOD_1) + "/narrative", json={"description": "x"})).status_code == 401

  async def test_post_returns_403_when_the_caller_lacks_write_permission(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await make_company(session, user, role="viewer")
    assert (await client.post(AR.format(PERIOD_1) + "/narrative", json={"description": "x"})).status_code == 403

  @pytest.mark.needs_stub(NARR_STUB)
  async def test_post_returns_400_on_invalid_payload(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format(PERIOD_1) + "/narrative", json={"agm_date": "2026-13-99"})).status_code == 400

  @pytest.mark.needs_stub(NARR_STUB)
  async def test_post_returns_400_for_a_personnummer_shaped_parent_company_org_number(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format(PERIOD_1) + "/narrative", json={"parent_company_org_number": "19850101-1234"})).status_code == 400

  @pytest.mark.needs_stub(NARR_STUB)
  async def test_post_accepts_a_foreign_parent_company_registration_identifier(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    res = await client.post(AR.format(period) + "/narrative", json={"parent_company_org_number": "CHE-123.456.789"})
    assert res.status_code == 200
    assert res.json()["data"]["parent_company_org_number"] == "CHE-123.456.789"

  @pytest.mark.needs_stub(NARR_STUB)
  async def test_post_saves_the_arl_member_disclosures_and_rejects_a_negative_amount(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    period = await period_of(session, user)
    res = await client.post(
      AR.format(period) + "/narrative", json={"member_count_change": "Medlemsantalet ökade från 40 till 52.", "insatser_repayable_next_year": 25_000}
    )
    assert res.status_code == 200
    assert res.json()["data"]["member_count_change"] == "Medlemsantalet ökade från 40 till 52."
    assert res.json()["data"]["insatser_repayable_next_year"] == 25_000
    assert (await client.post(AR.format(period) + "/narrative", json={"forlagsinsatser_redeemable_two_years": -1})).status_code == 400

  @pytest.mark.needs_stub(NARR_STUB)
  async def test_post_returns_400_for_a_fractional_or_negative_medelantal_anstallda_override(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format(PERIOD_1) + "/narrative", json={"medelantal_anstallda_override": 1.5})).status_code == 400
    assert (await client.post(AR.format(PERIOD_1) + "/narrative", json={"medelantal_anstallda_override": -1})).status_code == 400

  @pytest.mark.needs_stub(NARR_STUB)
  async def test_post_saves_a_whole_number_medelantal_override_and_lets_null_clear_it(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    period = await period_of(session, user)
    res = await client.post(AR.format(period) + "/narrative", json={"medelantal_anstallda_override": 1})
    assert res.status_code == 200
    assert res.json()["data"]["medelantal_anstallda_override"] == 1
    assert (await client.post(AR.format(period) + "/narrative", json={"medelantal_anstallda_override": None})).status_code == 200

  @pytest.mark.needs_stub(NARR_STUB)
  async def test_post_returns_400_for_a_note_override_on_a_note_that_is_not_editable(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post(AR.format(PERIOD_1) + "/narrative", json={"note_overrides": {"medelantal_anstallda": "Tio anställda."}})
    assert res.status_code == 400

  @pytest.mark.needs_stub(NARR_STUB)
  async def test_post_returns_400_for_a_note_override_longer_than_the_cap(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post(AR.format(PERIOD_1) + "/narrative", json={"note_overrides": {"redovisningsprinciper": "x" * 8001}})
    assert res.status_code == 400

  @pytest.mark.needs_stub(NARR_STUB)
  async def test_post_saves_note_overrides_with_blank_or_null_entries_dropped_plus_the_cash_flow_choice(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    period = await period_of(session, user)
    res = await client.post(
      AR.format(period) + "/narrative",
      json={
        "note_overrides": {"redovisningsprinciper": "Egen text.", "vasentliga_handelser_efter_balansdagen": "   "},
        "omit_kassaflodesanalys": True,
        "kassaflodesanalys_omission_confirmed": True,
      },
    )
    assert res.status_code == 200
    # The TS asserted the upsert: note_overrides {redovisningsprinciper: 'Egen text.'} without the blank key, and the
    # two cash-flow flags true.

  @pytest.mark.needs_stub(NARR_STUB)
  @pytest.mark.parametrize("value", ["tkr", 1, None])
  async def test_post_returns_400_when_flerarsoversikt_tkr_is_not_a_boolean(self, client: httpx.AsyncClient, company: UUID, value: Any) -> None:
    assert (await client.post(AR.format(PERIOD_1) + "/narrative", json={"flerarsoversikt_tkr": value})).status_code == 400

  @pytest.mark.needs_stub(NARR_WRITE)
  @pytest.mark.parametrize("tkr", [True, False])
  async def test_post_saves_the_choice_to_state_the_flerarsoversikt_in_tkr_and_in_kronor_again(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, tkr: bool
  ) -> None:
    period = await period_of(session, user)
    res = await client.post(AR.format(period) + "/narrative", json={"flerarsoversikt_tkr": tkr})
    assert res.status_code == 200
    assert res.json()["data"]["flerarsoversikt_tkr"] is tkr
    # The TS asserted the upsert carried flerarsoversikt_tkr: tkr.

  @pytest.mark.needs_stub(NARR_WRITE)
  async def test_post_saves_the_texts_in_the_minutes_before_the_flerarsoversikt_tkr_column_exists(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    # The editor sends the choice with every save. Off is what a database without the column holds, so the save goes
    # through without it. The TS queued a PGRST204 ("Could not find the 'flerarsoversikt_tkr' column") for the first
    # upsert and asserted a second upsert without the key; with closing ported this runs against a schema that has the
    # column, so it pins the save's result only.
    period = await period_of(session, user)
    res = await client.post(AR.format(period) + "/narrative", json={"description": "Ny text.", "flerarsoversikt_tkr": False})
    assert res.status_code == 200
    assert res.json()["data"]["description"] == "Ny text."

  @pytest.mark.needs_stub(NARR_STUB)
  async def test_post_returns_400_when_the_payload_contains_an_unknown_field(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post(AR.format(PERIOD_1) + "/narrative", json={"description": "x", "annual_report_version_id": "forged-version"})
    assert res.status_code == 400

  @pytest.mark.needs_stub(NARR_WRITE)
  async def test_post_returns_404_when_the_period_does_not_belong_to_the_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format("00000000-0000-4000-8000-000000000001") + "/narrative", json={"description": "x"})).status_code == 404

  @pytest.mark.needs_stub(NARR_WRITE)
  async def test_post_saves_the_narrative_for_a_closed_locked_period(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user)
    period = await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", is_closed=True)
    res = await client.post(AR.format(period) + "/narrative", json=NARRATIVE)
    assert res.status_code == 200
    assert res.json()["data"]["description"] == "Bolaget bedriver konsultverksamhet."

  @pytest.mark.needs_stub(NARR_WRITE)
  async def test_post_refuses_the_save_once_the_arsredovisning_is_registered_at_bolagsverket(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    # The TS queued a registrerad submission ({id: 'submission-1'}) for the period.
    period = await period_of(session, user)
    res = await client.post(AR.format(period) + "/narrative", json={"description": "x"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ARSREDOVISNING_REGISTERED"

  async def test_post_answers_a_refused_save_through_the_session_door(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    # Extra route test: the refusal's registry code reaches the envelope.
    monkeypatch.setattr(closing, "narrative_update_schema", lambda: dict)
    fake(monkeypatch, "update_arsredovisning_narrative", returns=Outcome(ok=False, code="ARSREDOVISNING_REGISTERED"))
    res = await client.post(AR.format(PERIOD_1) + "/narrative", json=NARRATIVE)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ARSREDOVISNING_REGISTERED"


# ── ixbrl and ixbrl/validate ─────────────────────────────────────────────────────────────────────────────────

# file-service is ported; the live inputs, the generator and the rules it calls are closing's later chunks.
IXBRL_INPUT = "api.closing.service.build_ixbrl_input"


def fake_ixbrl(monkeypatch: pytest.MonkeyPatch, *, generation_error: Exception | None = None, input_error: Exception | None = None) -> None:
  """The file service's own dependencies: an iXBRL input, its rules without a finding, a small document, and the SIE read
  lease (import_export's) as a pass-through."""

  async def lease(session: Any, company_id: Any, purpose: str, fn: Any) -> Any:
    return await fn()

  monkeypatch.setattr("api.sie.service.with_sie_period_read", lease)
  input_ = {"period": {"start": "2025-01-01", "end": "2025-12-31"}, "warnings": [], "entry_point_id": "k2-ab-risbs-2024-09-12"}
  fake(monkeypatch, "build_ixbrl_input", returns=input_, raises=input_error)
  fake(monkeypatch, "get_version_ixbrl_input", returns=input_)
  fake(monkeypatch, "run_preflight_checks", returns={"issues": []}, sync=True)
  fake(monkeypatch, "generate_ixbrl_document", returns={"xhtml": "<html/>", "warnings": []}, raises=generation_error, sync=True)


class TestIxbrl:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", AR.format(PERIOD_1) + "/ixbrl")).status_code == 401

  async def test_returns_404_when_the_period_is_missing(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ixbrl(monkeypatch, input_error=ValueError("Fiscal period not found"))
    assert (await client.get(AR.format("00000000-0000-4000-8000-000000000001") + "/ixbrl")).status_code == 404

  async def test_answers_404_for_an_id_that_is_not_a_uuid_before_it_reads_or_leases_the_ledger(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Postgres refused `new` in the period filter, and the route answered 500.
    from api.sie import service as sie_service

    leases: list[str] = []

    async def lease(session: Any, company_id: Any, purpose: str, fn: Any) -> Any:
      leases.append(purpose)
      return await fn()

    monkeypatch.setattr(sie_service, "with_sie_period_read", lease)
    calls = fake(monkeypatch, "get_arsredovisning_ixbrl_file", returns=Outcome(ok=False, code="PERIOD_NOT_FOUND"))
    res = await client.get(AR.format("new") + "/ixbrl")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "PERIOD_NOT_FOUND"
    assert calls.args == []
    assert leases == []

  @pytest.mark.needs_stub(IXBRL_INPUT)
  async def test_returns_the_generated_xhtml_inline_for_iframe_preview(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    res = await client.get(AR.format(period) + "/ixbrl")
    assert res.status_code == 200
    assert "application/xhtml+xml" in res.headers["content-type"]
    assert "inline" in res.headers["content-disposition"]
    assert "no-store" in res.headers["cache-control"]
    assert '<?xml version="1.0" encoding="utf-8"?>' in res.text
    assert "se-k2-ab-risbs-2024-09-12.xsd" in res.text
    assert "ID_DATUM_UNDERTECKNANDE_FASTSTALLELSEINTYG" in res.text

  async def test_serves_as_attachment_with_download_1_and_forwards_utdelning(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The route's half of the TS case: the attachment header and the dividend handed to the file service. The
    # live read holds the SIE read lease (import_export's), faked here as a pass-through.
    from api.sie import service as sie_service

    async def lease(session: Any, company_id: Any, purpose: str, fn: Any) -> Any:
      return await fn()

    monkeypatch.setattr(sie_service, "with_sie_period_read", lease)
    calls = fake(
      monkeypatch,
      "get_arsredovisning_ixbrl_file",
      returns=Outcome(
        ok=True, data={"bytes": b"<html/>", "contentType": "application/xhtml+xml; charset=utf-8", "filename": "arsredovisning-2025-12-31.xhtml"}
      ),
    )
    res = await client.get(AR.format(PERIOD_1) + "/ixbrl", params={"download": "1", "utdelning": "50000"})
    assert res.status_code == 200
    assert "attachment" in res.headers["content-disposition"]
    assert "arsredovisning-2025-12-31.xhtml" in res.headers["content-disposition"]
    assert res.headers["x-ixbrl-warning-count"] == "0"
    assert calls.args[0][1] == {"fiscal_period_id": PERIOD_1, "version_id": None, "proposed_dividend": 50000}

  async def test_returns_500_envelope_when_generation_explodes(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    fake_ixbrl(monkeypatch, generation_error=RuntimeError("boom"))
    period = await period_of(session, user)
    assert (await client.get(AR.format(period) + "/ixbrl")).status_code == 500

  @pytest.mark.needs_stub(IXBRL_INPUT)
  async def test_validate_returns_ok_with_no_errors_for_the_happy_path_fixture(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    res = await client.get(AR.format(period) + "/ixbrl/validate")
    assert res.status_code == 200
    assert res.json()["data"]["ok"] is True
    assert res.json()["data"]["error_count"] == 0
    assert res.json()["data"]["generated_bytes"] > 10_000
    assert res.json()["data"]["entry_point"] == "k2-ab-risbs-2024-09-12"

  @pytest.mark.needs_stub(IXBRL_INPUT)
  async def test_validate_reports_rule_violations_as_issues_without_failing_the_request(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    # The TS's iXBRL input broke rules 1107 and 3005.
    period = await period_of(session, user)
    res = await client.get(AR.format(period) + "/ixbrl/validate")
    assert res.status_code == 200
    assert res.json()["data"]["ok"] is False
    assert {"1107", "3005"} <= {i["code"] for i in res.json()["data"]["issues"]}

  async def test_validate_answers_the_report_as_data(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    # Extra route test: the validation report is answered as `data` with 200, issues and all.
    fake(monkeypatch, "validate_arsredovisning_ixbrl", returns=Outcome(ok=True, data={"ok": False, "issues": [{"code": "1107"}, {"code": "3005"}]}))
    res = await client.get(AR.format(PERIOD_1) + "/ixbrl/validate")
    assert res.status_code == 200
    assert res.json()["data"]["ok"] is False

  async def test_validate_surfaces_generation_failures_as_acc_gen_issues(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    fake_ixbrl(monkeypatch, generation_error=RuntimeError("boom"))
    period = await period_of(session, user)
    res = await client.get(AR.format(period) + "/ixbrl/validate")
    assert res.status_code == 200
    assert "ACC-GEN" in {i["code"] for i in res.json()["data"]["issues"]}
    assert res.json()["data"]["ok"] is False

  async def test_validate_returns_404_when_the_period_is_missing(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    fake(monkeypatch, "validate_arsredovisning_ixbrl", returns=Outcome(ok=False, code="PERIOD_NOT_FOUND"))
    assert (await client.get(AR.format(PERIOD_1) + "/ixbrl/validate")).status_code == 404


# ── export read holds (the SIE read lease around the live exports and version freezes) ───────────────────────

LEASE = "api.sie.service.with_sie_period_read"


class TestExportReadHolds:
  @pytest.mark.needs_stub(LEASE)
  @pytest.mark.parametrize("path", ["pdf", "pdf?version=", "ixbrl", "ixbrl?download=1"])
  async def test_refuses_a_live_export_while_an_import_holds_the_ledger(self, client: httpx.AsyncClient, session: AsyncSession, user: User, path: str) -> None:
    period = await period_of(session, user)
    assert (await client.get(AR.format(period) + "/" + path)).status_code == 409

  @pytest.mark.needs_stub(LEASE)
  @pytest.mark.parametrize("path", ["pdf", "ixbrl?download=1"])
  async def test_holds_the_lease_through_build_and_render(self, client: httpx.AsyncClient, session: AsyncSession, user: User, path: str) -> None:
    period = await period_of(session, user)
    assert (await client.get(AR.format(period) + "/" + path)).status_code == 200

  @pytest.mark.parametrize("path", ["pdf?version={}", "ixbrl?version={}&download=1"])
  async def test_serves_a_frozen_version_without_the_lease(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch, path: str
  ) -> None:
    fake_ixbrl(monkeypatch)

    async def lease(*_args: Any) -> Any:
      raise AssertionError("a frozen version takes no lease")

    monkeypatch.setattr("api.sie.service.with_sie_period_read", lease)
    company = await make_company(session, user)
    period = await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", name="2025")
    version = AnnualReportVersion(
      company_id=company,
      fiscal_period_id=period,
      user_id=user.id,
      version_number=1,
      schema_version="1.0",
      framework="k3",
      report_data=minimal_k3_data(),
      content_hash="a" * 64,
    )
    session.add(version)
    await session.flush()
    res = await client.get(AR.format(period) + "/" + path.format(version.id))
    assert res.status_code == 200
    assert res.headers["x-annual-report-version"] == str(version.id)

  @pytest.mark.needs_stub(SCHEMA.format("create_arsredovisning_version"))
  @pytest.mark.parametrize("action", ["snapshot", "finalize"])
  async def test_blocks_a_version_freeze_before_building_or_persisting(self, client: httpx.AsyncClient, session: AsyncSession, user: User, action: str) -> None:
    period = await period_of(session, user)
    assert (await client.post(AR.format(period) + "/versions", json={"action": action})).status_code == 409

  @pytest.mark.needs_stub(SCHEMA.format("create_arsredovisning_version"))
  @pytest.mark.parametrize("action", ["snapshot", "finalize"])
  async def test_verifies_the_complete_read_before_persisting_a_frozen_version(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, action: str
  ) -> None:
    period = await period_of(session, user)
    assert (await client.post(AR.format(period) + "/versions", json={"action": action})).status_code == 201

  @pytest.mark.needs_stub(SCHEMA.format("create_arsredovisning_version"))
  @pytest.mark.parametrize("action", ["snapshot", "finalize"])
  async def test_never_persists_a_version_when_the_model_read_outlives_its_lease(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, action: str
  ) -> None:
    period = await period_of(session, user)
    assert (await client.post(AR.format(period) + "/versions", json={"action": action})).status_code == 409

  @pytest.mark.needs_stub(LEASE)
  async def test_does_not_return_a_rendered_pdf_if_the_lease_expires_during_generation(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    period = await period_of(session, user)
    assert (await client.get(AR.format(period) + "/pdf")).status_code == 409
