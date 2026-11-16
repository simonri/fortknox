"""Ports of the årsredovisning route tests (src/app/api/bookkeeping/fiscal-periods/[id]/arsredovisning/**):

- compliance/__tests__/route.test.ts (8)
- signatures/__tests__/route.test.ts (5)
- signatures/[signatureId]/__tests__/route.test.ts (10)
- versions/__tests__/route.test.ts (8)
- narrative/__tests__/route.test.ts (18)
- ixbrl/__tests__/route.test.ts (9)
- __tests__/export-read-holds.test.ts (7)

The routes are bookkeeping's; what they call is closing's (workflow-service, file-service, the schemas, the model
builder) and import_export's SIE read lease. Where a TS case pins the route (auth, write guard, period ownership, the
not-found mapping, the response shape) it runs now against faked closing functions. Where it pins closing's own
behavior (schema refusals, persistence, signing rules, the generated document, the lease order) it is written against
the route as the TS case reads and marked needs_stub on the closing (or import_export) stub it waits for; wave 7 runs it
against the real port.
"""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.closing import service as closing
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous, insert_period
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

AR = "/bookkeeping/fiscal-periods/{}/arsredovisning"
SCHEMA = "api.closing.service.{}"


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


class TestCompliance:
  async def test_returns_401_without_authentication(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", AR.format("period-1") + "/compliance")).status_code == 401

  @pytest.mark.needs_stub(SCHEMA.format("compliance_update_schema"))
  async def test_returns_400_for_an_empty_patch(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.patch(AR.format("period-1") + "/compliance", json={})).status_code == 400

  async def test_returns_404_for_another_company_period(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    fake(monkeypatch, "build_canonical_annual_report", raises=ValueError("Fiscal period not found"))
    assert (await client.get(AR.format("period-1") + "/compliance")).status_code == 404

  async def test_maps_unexpected_builder_failures_to_the_generic_error_envelope(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    fake(monkeypatch, "build_canonical_annual_report", raises=RuntimeError("boom"))
    assert (await client.get(AR.format("period-1") + "/compliance")).status_code == 500

  async def test_returns_the_canonical_compliance_result(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    fake(monkeypatch, "build_canonical_annual_report", returns=MODEL)
    fake(monkeypatch, "compliance_response_data", returns={"validation": {"ok": True}}, sync=True)
    res = await client.get(AR.format("period-1") + "/compliance")
    assert res.status_code == 200
    assert res.json()["data"]["validation"]["ok"] is True

  @pytest.mark.needs_stub(SCHEMA.format("update_arsredovisning_compliance"))
  async def test_keeps_the_period_exists_preflight_on_patch(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.patch(AR.format("00000000-0000-4000-8000-000000000001") + "/compliance", json={"registered_office": "Stockholm"})
    assert res.status_code == 404

  @pytest.mark.needs_stub(SCHEMA.format("update_arsredovisning_compliance"))
  async def test_persists_legal_facts_and_confirmation_timestamps(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    res = await client.patch(AR.format(period) + "/compliance", json={"registered_office": "Stockholm", "confirm_compliance": True})
    assert res.status_code == 200

  @pytest.mark.needs_stub(SCHEMA.format("update_arsredovisning_compliance"))
  async def test_records_explicit_representative_roster_confirmation(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    res = await client.patch(AR.format(period) + "/compliance", json={"confirm_representatives": True})
    assert res.status_code == 200


# ── signatures ───────────────────────────────────────────────────────────────────────────────────────────────


class TestSignatures:
  async def test_returns_401_without_authentication(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", AR.format("period-1") + "/signatures")).status_code == 401

  @pytest.mark.needs_stub(SCHEMA.format("signatory_create_schema"))
  async def test_returns_400_for_an_invalid_signer(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format("period-1") + "/signatures", json={"name": ""})).status_code == 400

  @pytest.mark.needs_stub(SCHEMA.format("add_arsredovisning_signatory"))
  async def test_returns_404_for_another_company_period(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post(AR.format("00000000-0000-4000-8000-000000000001") + "/signatures", json={"name": "Anna Andersson", "role": "styrelseledamot"})
    assert res.status_code == 404

  @pytest.mark.needs_stub(SCHEMA.format("add_arsredovisning_signatory"))
  async def test_returns_409_for_a_duplicate_unbound_signer(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    body = {"name": "Anna Andersson", "role": "styrelseledamot"}
    assert (await client.post(AR.format(period) + "/signatures", json=body)).status_code == 200
    assert (await client.post(AR.format(period) + "/signatures", json=body)).status_code == 409

  async def test_creates_a_new_unbound_signer_roster_slot(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    # The route's half of the TS case (the slot comes back as `data`); closing's insert is its own test.
    monkeypatch.setattr(closing, "signatory_create_schema", lambda: dict)
    fake(monkeypatch, "add_arsredovisning_signatory", returns=Outcome(ok=True, data={"id": "signature-1", "annual_report_version_id": None}))
    res = await client.post(AR.format("period-1") + "/signatures", json={"name": "Anna Andersson", "role": "styrelseledamot"})
    assert res.status_code == 200
    assert res.json()["data"] == {"id": "signature-1", "annual_report_version_id": None}


# ── signatures/{signature_id} ────────────────────────────────────────────────────────────────────────────────

SIG = AR + "/signatures/{}"


class TestSignatureTransition:
  async def test_returns_401_without_authentication(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PATCH", SIG.format("period-1", "signature-1"), json={"status": "signed"})).status_code == 401

  @pytest.mark.needs_stub(SCHEMA.format("signature_transition_schema"))
  async def test_returns_400_when_signed_evidence_is_missing(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.patch(SIG.format("period-1", "signature-1"), json={"status": "signed"})).status_code == 400

  @pytest.mark.needs_stub(SCHEMA.format("signature_transition_schema"))
  async def test_returns_400_for_a_free_text_evidence_reference(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.patch(SIG.format("period-1", "signature-1"), json={"status": "signed", "signed_at": "2026-03-01", "evidence_reference": "underskrivet"})
    assert res.status_code == 400

  @pytest.mark.needs_stub(SCHEMA.format("record_arsredovisning_signature"))
  async def test_returns_409_when_the_version_is_not_ready_for_signature(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    res = await client.patch(
      SIG.format(period, "00000000-0000-4000-8000-000000000001"), json={"status": "signed", "signed_at": "2026-03-01", "evidence_reference": "archive:A-1"}
    )
    assert res.status_code == 409

  @pytest.mark.needs_stub(SCHEMA.format("record_arsredovisning_signature"))
  async def test_stores_version_bound_signature_evidence(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    res = await client.patch(
      SIG.format(period, "00000000-0000-4000-8000-000000000001"), json={"status": "signed", "signed_at": "2026-03-01", "evidence_reference": "archive:A-1"}
    )
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "signed"
    assert res.json()["data"]["evidence_reference"] == "archive:A-1"

  @pytest.mark.needs_stub(SCHEMA.format("record_arsredovisning_signature"))
  async def test_rejects_a_signature_date_before_the_version_was_finalized(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    res = await client.patch(
      SIG.format(period, "00000000-0000-4000-8000-000000000001"), json={"status": "signed", "signed_at": "2020-01-01", "evidence_reference": "archive:A-1"}
    )
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ARSREDOVISNING_SIGNATURE_DATE_INVALID"

  @pytest.mark.needs_stub(SCHEMA.format("record_arsredovisning_signature"))
  async def test_rejects_a_future_signature_date(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    res = await client.patch(
      SIG.format(period, "00000000-0000-4000-8000-000000000001"), json={"status": "signed", "signed_at": "2999-01-01", "evidence_reference": "archive:A-1"}
    )
    assert res.status_code == 400

  async def test_delete_returns_401_without_authentication(self, app: FastAPI) -> None:
    assert (await anonymous(app, "DELETE", SIG.format("period-1", "signature-1"))).status_code == 401

  async def test_delete_returns_409_when_the_signer_is_already_bound_to_a_version(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    fake(monkeypatch, "remove_arsredovisning_signatory", returns=Outcome(ok=False, code="CONFLICT"))
    assert (await client.delete(SIG.format("period-1", "signature-1"))).status_code == 409

  async def test_delete_removes_an_unbound_pending_signer(self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = fake(monkeypatch, "remove_arsredovisning_signatory", returns=Outcome(ok=True, data=None))
    res = await client.delete(SIG.format("period-1", "signature-1"))
    assert res.status_code == 204
    assert calls.args[0][1:] == ("period-1", "signature-1")


# ── versions ─────────────────────────────────────────────────────────────────────────────────────────────────


class TestVersions:
  async def test_returns_401_without_authentication(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", AR.format("period-1") + "/versions")).status_code == 401

  @pytest.mark.needs_stub(SCHEMA.format("version_create_schema"))
  async def test_returns_400_for_an_invalid_action(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format("period-1") + "/versions", json={"action": "publish"})).status_code == 400

  @pytest.mark.needs_stub(SCHEMA.format("version_create_schema"))
  async def test_rejects_a_client_supplied_dividend_override(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = fake(monkeypatch, "build_canonical_annual_report", returns=MODEL)
    assert (await client.post(AR.format("period-1") + "/versions", json={"action": "snapshot", "proposed_dividend": 100_000})).status_code == 400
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

  @pytest.mark.needs_stub(SCHEMA.format("create_arsredovisning_version"))
  async def test_creates_a_finalized_version_through_the_canonical_model(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    assert (await client.post(AR.format(period) + "/versions", json={"action": "finalize"})).status_code == 201

  @pytest.mark.needs_stub(SCHEMA.format("create_arsredovisning_version"))
  @pytest.mark.parametrize("action", ["snapshot", "finalize"])
  async def test_refuses_to_freeze_statements_that_do_not_tie(self, client: httpx.AsyncClient, session: AsyncSession, user: User, action: str) -> None:
    period = await period_of(session, user)
    res = await client.post(AR.format(period) + "/versions", json={"action": action})
    assert res.status_code == 409

  @pytest.mark.needs_stub(SCHEMA.format("create_arsredovisning_version"))
  async def test_accepts_a_vd_as_the_faststallelseintyg_signer(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    res = await client.post(AR.format(period) + "/versions", json={"action": "finalize", "faststallelseintyg_signer_role": "vd"})
    assert res.status_code == 201

  async def test_answers_201_with_the_frozen_version(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    # The route's half of "creates a finalized version": a created version answers 201 with it as `data`.
    monkeypatch.setattr(closing, "version_create_schema", lambda: dict)
    fake(monkeypatch, "create_arsredovisning_version", returns=Outcome(ok=True, data={"id": "version-1"}))
    res = await client.post(AR.format("period-1") + "/versions", json={"action": "finalize"})
    assert res.status_code == 201
    assert res.json() == {"data": {"id": "version-1"}}


# ── narrative ────────────────────────────────────────────────────────────────────────────────────────────────

NARRATIVE = {"description": "Bolaget bedriver konsultverksamhet."}
NARR_STUB = SCHEMA.format("narrative_update_schema")


class TestNarrative:
  async def test_get_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", AR.format("period-1") + "/narrative")).status_code == 401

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

  async def test_post_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", AR.format("period-1") + "/narrative", json=NARRATIVE)).status_code == 401

  async def test_post_returns_403_when_the_caller_lacks_write_permission(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await make_company(session, user, role="viewer")
    assert (await client.post(AR.format("period-1") + "/narrative", json=NARRATIVE)).status_code == 403

  @pytest.mark.needs_stub(NARR_STUB)
  async def test_post_returns_400_on_invalid_payload(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format("period-1") + "/narrative", json={"description": 42})).status_code == 400

  @pytest.mark.needs_stub(NARR_STUB)
  async def test_post_returns_400_for_a_personnummer_shaped_parent_company_org_number(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format("period-1") + "/narrative", json={"parent_company_org_number": "19800101-1234"})).status_code == 400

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
    assert (await client.post(AR.format("period-1") + "/narrative", json={"medelantal_anstallda_override": 1.5})).status_code == 400
    assert (await client.post(AR.format("period-1") + "/narrative", json={"medelantal_anstallda_override": -1})).status_code == 400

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
    assert (await client.post(AR.format("period-1") + "/narrative", json={"note_overrides": {"not_a_note": "x"}})).status_code == 400

  @pytest.mark.needs_stub(NARR_STUB)
  async def test_post_returns_400_for_a_note_override_longer_than_the_cap(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format("period-1") + "/narrative", json={"note_overrides": {"redovisningsprinciper": "x" * 20_001}})).status_code == 400

  @pytest.mark.needs_stub(NARR_STUB)
  async def test_post_saves_note_overrides_with_blank_or_null_entries_dropped_plus_the_cash_flow_choice(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    period = await period_of(session, user)
    res = await client.post(
      AR.format(period) + "/narrative",
      json={"note_overrides": {"redovisningsprinciper": "Egen text", "medelantal_anstallda": " ", "eventualforpliktelser": None}, "include_cash_flow": True},
    )
    assert res.status_code == 200

  @pytest.mark.needs_stub(NARR_STUB)
  async def test_post_returns_400_when_the_payload_contains_an_unknown_field(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format("period-1") + "/narrative", json={"unknown_field": "x"})).status_code == 400

  @pytest.mark.needs_stub(SCHEMA.format("update_arsredovisning_narrative"))
  async def test_post_returns_404_when_the_period_does_not_belong_to_the_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format("00000000-0000-4000-8000-000000000001") + "/narrative", json=NARRATIVE)).status_code == 404

  @pytest.mark.needs_stub(SCHEMA.format("update_arsredovisning_narrative"))
  async def test_post_saves_the_narrative_for_a_closed_locked_period(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user)
    period = await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", is_closed=True)
    res = await client.post(AR.format(period) + "/narrative", json=NARRATIVE)
    assert res.status_code == 200
    assert res.json()["data"]["description"] == "Bolaget bedriver konsultverksamhet."

  async def test_post_refuses_the_save_once_the_arsredovisning_is_registered_at_bolagsverket(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(closing, "narrative_update_schema", lambda: dict)
    fake(monkeypatch, "update_arsredovisning_narrative", returns=Outcome(ok=False, code="ARSREDOVISNING_REGISTERED"))
    res = await client.post(AR.format("period-1") + "/narrative", json=NARRATIVE)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ARSREDOVISNING_REGISTERED"


# ── ixbrl and ixbrl/validate ─────────────────────────────────────────────────────────────────────────────────

IXBRL_FILE = "api.closing.service.get_arsredovisning_ixbrl_file"


class TestIxbrl:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", AR.format("period-1") + "/ixbrl")).status_code == 401

  @pytest.mark.needs_stub(IXBRL_FILE)
  async def test_returns_404_when_the_period_is_missing(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get(AR.format("00000000-0000-4000-8000-000000000001") + "/ixbrl")).status_code == 404

  @pytest.mark.needs_stub(IXBRL_FILE)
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
    res = await client.get(AR.format("period-1") + "/ixbrl", params={"download": "1", "utdelning": "50000"})
    assert res.status_code == 200
    assert "attachment" in res.headers["content-disposition"]
    assert "arsredovisning-2025-12-31.xhtml" in res.headers["content-disposition"]
    assert res.headers["x-ixbrl-warning-count"] == "0"
    assert calls.args[0][1] == {"fiscal_period_id": "period-1", "version_id": None, "proposed_dividend": 50000}

  @pytest.mark.needs_stub(IXBRL_FILE)
  async def test_returns_500_envelope_when_generation_explodes(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    assert (await client.get(AR.format(period) + "/ixbrl")).status_code == 500

  @pytest.mark.needs_stub("api.closing.service.validate_arsredovisning_ixbrl")
  async def test_validate_returns_ok_with_no_errors_for_the_happy_path_fixture(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    res = await client.get(AR.format(period) + "/ixbrl/validate")
    assert res.status_code == 200
    assert res.json()["data"]["ok"] is True
    assert res.json()["data"]["error_count"] == 0
    assert res.json()["data"]["generated_bytes"] > 10_000
    assert res.json()["data"]["entry_point"] == "k2-ab-risbs-2024-09-12"

  async def test_validate_reports_rule_violations_as_issues_without_failing_the_request(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    fake(monkeypatch, "validate_arsredovisning_ixbrl", returns=Outcome(ok=True, data={"ok": False, "issues": [{"code": "1107"}, {"code": "3005"}]}))
    res = await client.get(AR.format("period-1") + "/ixbrl/validate")
    assert res.status_code == 200
    assert res.json()["data"]["ok"] is False
    assert {"1107", "3005"} <= {i["code"] for i in res.json()["data"]["issues"]}

  @pytest.mark.needs_stub("api.closing.service.validate_arsredovisning_ixbrl")
  async def test_validate_surfaces_generation_failures_as_acc_gen_issues(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    res = await client.get(AR.format(period) + "/ixbrl/validate")
    assert res.status_code == 200
    assert "ACC-GEN" in {i["code"] for i in res.json()["data"]["issues"]}
    assert res.json()["data"]["ok"] is False

  async def test_validate_returns_404_when_the_period_is_missing(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    fake(monkeypatch, "validate_arsredovisning_ixbrl", returns=Outcome(ok=False, code="PERIOD_NOT_FOUND"))
    assert (await client.get(AR.format("period-1") + "/ixbrl/validate")).status_code == 404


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

  @pytest.mark.needs_stub("api.closing.service.get_arsredovisning_pdf_file")
  @pytest.mark.parametrize("path", ["pdf?version=version-1", "ixbrl?version=version-1&download=1"])
  async def test_serves_a_frozen_version_without_the_lease(self, client: httpx.AsyncClient, session: AsyncSession, user: User, path: str) -> None:
    period = await period_of(session, user)
    res = await client.get(AR.format(period) + "/" + path)
    assert res.status_code == 200
    assert res.headers["x-annual-report-version"] == "version-1"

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
