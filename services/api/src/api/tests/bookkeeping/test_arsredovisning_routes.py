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
behavior (schema refusals, persistence, signing rules, the generated document, the lease order) it runs against closing's
port and the rows it needs, or is marked needs_stub on the stub it still waits for; wave 7 runs
those. The model builder, the iXBRL input, rules and generator and the read lease are faked where a case is not about them.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.annual_report import file_service
from api.annual_report.narrative_service import upsert_narrative
from api.closing import service as closing
from api.models.closing import AnnualReportVersion, ArsredovisningSubmission
from api.models.user import User
from api.parties.rpc import RpcError
from api.tests.annual_report.ixbrl_inputs import make_input, set_total
from api.tests.annual_report.report_data import minimal_k3_data
from api.tests.annual_report.versions import ReportVersions
from api.tests.bookkeeping.conftest import anonymous, insert_period
from api.tests.fixtures.pg import Seeded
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


@pytest_asyncio.fixture
async def reported(session: AsyncSession, user: User) -> ReportVersions:
  """The user's company and its 2025."""
  company = await make_company(session, user)
  return ReportVersions(session, Seeded(user.id, company, await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", name="2025")))


def reported_url(reported: ReportVersions) -> str:
  return AR.format(reported.seeded.fiscal_period_id)


@dataclass
class Built:
  """The model the builder answers with, and the options of each call."""

  model: Any
  calls: list[dict[str, Any]] = field(default_factory=list)


@pytest.fixture
def built(reported: ReportVersions, monkeypatch: pytest.MonkeyPatch) -> Built:
  answer = Built(reported.model())

  async def build(_session: Any, company_id: UUID, fiscal_period_id: str, **options: Any) -> Any:
    assert (company_id, fiscal_period_id) == (reported.seeded.company_id, str(reported.seeded.fiscal_period_id))
    answer.calls.append(options)
    return answer.model

  monkeypatch.setattr(closing, "build_canonical_annual_report", build)
  return answer


@pytest.fixture
def leased(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  """The purposes the SIE read lease was taken for."""
  purposes: list[str] = []

  async def lease(_session: Any, _company_id: Any, purpose: str, read: Any) -> Any:
    purposes.append(purpose)
    return await read()

  monkeypatch.setattr("api.sie.service.with_sie_period_read", lease)
  return purposes


MODEL = {
  "report": {"accounting_framework": "k2"},
  "profile": {},
  "disclosures": {},
  "eligibility": {},
  "validation": {"ok": True},
  "entity_type": "aktiebolag",
}


# ── compliance ───────────────────────────────────────────────────────────────────────────────────────────────
# The TS queued the period-ownership read and mocked upsertAnnualReportProfile and the model builder; these cases have the
# period row and read the profile row back.


class TestCompliance:
  async def test_returns_401_without_authentication(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", AR.format(PERIOD_1) + "/compliance")).status_code == 401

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

  async def test_keeps_the_period_exists_preflight_on_patch(self, client: httpx.AsyncClient, company: UUID) -> None:
    # No period row: 404 before any profile write.
    res = await client.patch(AR.format("00000000-0000-4000-8000-000000000001") + "/compliance", json={"is_public_limited_company": False})
    assert res.status_code == 404

  async def test_persists_legal_facts_and_confirmation_timestamps(self, client: httpx.AsyncClient, reported: ReportVersions, built: Built) -> None:
    res = await client.patch(reported_url(reported) + "/compliance", json={"is_public_limited_company": False, "k2_assessment_confirmed": True})
    assert res.status_code == 200, res.text
    assert res.json()["data"]["validation"]["ok"] is True
    profile = (await reported.session.execute(text("SELECT * FROM annual_report_profiles"))).mappings().one()
    assert profile["is_public_limited_company"] is False
    assert profile["k2_assessment_confirmed_at"] is not None
    assert (profile["narrative_confirmed_at"], profile["signer_roster_confirmed_at"]) == (None, None)
    assert built.calls == [{"stage": "draft", "include_ixbrl": False}]

  async def test_records_explicit_representative_roster_confirmation(self, client: httpx.AsyncClient, reported: ReportVersions, built: Built) -> None:
    confirmed = text("SELECT signer_roster_confirmed_at IS NOT NULL FROM annual_report_profiles")
    for answer in (True, False):
      res = await client.patch(reported_url(reported) + "/compliance", json={"signer_roster_confirmed": answer})
      assert res.status_code == 200
      assert await reported.session.scalar(confirmed) is answer


# ── signatures ───────────────────────────────────────────────────────────────────────────────────────────────

SIGNER = {"role": "Styrelseledamot", "signer_name": "Anna Andersson"}


class TestSignatures:
  async def test_returns_401_without_authentication(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", AR.format(PERIOD_1) + "/signatures")).status_code == 401

  async def test_returns_400_for_an_invalid_signer(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format(PERIOD_1) + "/signatures", json={"role": "Administrator"})).status_code == 400

  async def test_returns_404_for_another_company_period(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format("00000000-0000-4000-8000-000000000001") + "/signatures", json=SIGNER)).status_code == 404

  async def test_returns_409_for_a_duplicate_unbound_signer(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    # The TS queued an existing unbound slot for the same signer; here the first POST creates it.
    period = await period_of(session, user)
    assert (await client.post(AR.format(period) + "/signatures", json=SIGNER)).status_code == 200
    duplicate = await client.post(AR.format(period) + "/signatures", json={**SIGNER, "signer_name": " anna andersson "})
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "ARSREDOVISNING_SIGNER_ALREADY_EXISTS"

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
# `signing` is what the TS queued: the version VERSION_ID, ready_for_signature since 2026-03-01T08:00Z; each case adds the
# pending slot SIGNATURE_1 and the version's other slots.

SIG = AR + "/signatures/{}"
VERSION_ID = "123e4567-e89b-12d3-a456-426614174000"
SIGNED = {
  "status": "signed",
  "annual_report_version_id": VERSION_ID,
  "signing_method": "paper_original",
  "evidence_reference": "archive:A-1",
  "signed_at": "2026-03-01T10:00:00.000Z",
}


REVISOR = "Auktoriserad revisor"
E_SIGNED = {**SIGNED, "signing_method": "advanced_e_signature", "evidence_reference": "receipt:esign-1"}


@pytest_asyncio.fixture
async def signing(reported: ReportVersions) -> ReportVersions:
  await reported.add(UUID(VERSION_ID))
  return reported


async def pending(signing: ReportVersions, role: str = "Styrelseledamot", name: str = "Anna Andersson") -> None:
  await signing.slot(UUID(VERSION_ID), role, name, slot_id=UUID(SIGNATURE_1))


async def record(client: httpx.AsyncClient, signing: ReportVersions, body: dict[str, Any]) -> httpx.Response:
  return await client.patch(reported_url(signing) + f"/signatures/{SIGNATURE_1}", json=body)


async def stored_slot(signing: ReportVersions) -> Any:
  return (await signing.session.execute(text("SELECT * FROM arsredovisning_signature_requests WHERE id = :id"), {"id": SIGNATURE_1})).mappings().one()


async def refused(response: httpx.Response, signing: ReportVersions, code: str, status: int = 409) -> None:
  assert (response.status_code, response.json()["error"]["code"]) == (status, code)
  assert (await stored_slot(signing))["status"] == "pending"


class TestSignatureTransition:
  async def test_returns_401_without_authentication(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PATCH", SIG.format(PERIOD_1, SIGNATURE_1), json=SIGNED)).status_code == 401

  async def test_returns_400_when_signed_evidence_is_missing(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.patch(SIG.format(PERIOD_1, SIGNATURE_1), json={"status": "signed"})).status_code == 400

  async def test_returns_400_for_a_free_text_evidence_reference(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.patch(SIG.format(PERIOD_1, SIGNATURE_1), json={**SIGNED, "evidence_reference": "Original i arkiv A-1"})
    assert res.status_code == 400

  async def test_returns_409_when_the_version_is_not_ready_for_signature(self, client: httpx.AsyncClient, reported: ReportVersions) -> None:
    missing = await client.patch(reported_url(reported) + f"/signatures/{SIGNATURE_1}", json=SIGNED)
    assert (missing.status_code, missing.json()["error"]["code"]) == (409, "ARSREDOVISNING_VERSION_NOT_SIGNABLE")
    await reported.add(UUID(VERSION_ID), status="superseded")
    await pending(reported)
    await refused(await record(client, reported, SIGNED), reported, "ARSREDOVISNING_VERSION_NOT_SIGNABLE")

  async def test_refuses_bankid_typed_by_hand(self, client: httpx.AsyncClient, signing: ReportVersions) -> None:
    # Only the BankID signing in Accounted sets it; nothing is written.
    await pending(signing)
    await refused(await record(client, signing, {**SIGNED, "signing_method": "bankid"}), signing, "SIGNING_METHOD_RESERVED", 422)

  async def test_refuses_evidence_by_hand_on_a_version_that_already_carries_a_bankid_signature(
    self, client: httpx.AsyncClient, signing: ReportVersions
  ) -> None:
    # No BankID request covers the slot any more (also after its request was cancelled).
    await pending(signing)
    await signing.slot(UUID(VERSION_ID), "VD", "Karin Olsson", signed="bankid")
    await refused(await record(client, signing, SIGNED), signing, "ARSREDOVISNING_SIGNING_TRACK_MIXED")

  async def test_records_an_electronic_pateckning_on_a_version_the_board_signed_with_bankid(self, client: httpx.AsyncClient, signing: ReportVersions) -> None:
    await signing.slot(UUID(VERSION_ID), signed="bankid")
    await signing.slot(UUID(VERSION_ID), "Verkställande direktör", "Karin Olsson", signed="bankid")
    await pending(signing, REVISOR, "Rut Revisor")
    await signing.confirm_roster(auditor_report_required=True, auditor_firm_name=" Revisionsbyrån AB ", auditor_opinion="unmodified")
    res = await record(client, signing, E_SIGNED)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["status"] == "signed"
    slot = await stored_slot(signing)
    assert (slot["status"], slot["signing_method"]) == ("signed", "advanced_e_signature")
    assert (slot["pateckning_opinion"], slot["pateckning_firm_name"]) == ("unmodified", "Revisionsbyrån AB")

  async def test_refuses_a_paper_pateckning_on_a_version_the_board_signed_electronically(self, client: httpx.AsyncClient, signing: ReportVersions) -> None:
    # ÅRL 2 kap. 5 och 7 §§.
    await signing.slot(UUID(VERSION_ID), signed="bankid")
    await pending(signing, REVISOR)
    await refused(await record(client, signing, SIGNED), signing, "ARSREDOVISNING_PATECKNING_MEDIUM_MIXED")

  async def test_refuses_an_electronic_pateckning_on_a_paper_original(self, client: httpx.AsyncClient, signing: ReportVersions) -> None:
    await signing.slot(UUID(VERSION_ID), signed="paper_original")
    await pending(signing, REVISOR)
    await refused(await record(client, signing, E_SIGNED), signing, "ARSREDOVISNING_PATECKNING_MEDIUM_MIXED")

  async def test_refuses_the_pateckning_before_the_whole_board_has_signed(self, client: httpx.AsyncClient, signing: ReportVersions) -> None:
    await signing.slot(UUID(VERSION_ID), signed="paper_original")
    await signing.slot(UUID(VERSION_ID), name="Karin Olsson")
    await pending(signing, REVISOR)
    await refused(await record(client, signing, SIGNED), signing, "ARSREDOVISNING_PATECKNING_BEFORE_BOARD")

  async def test_refuses_the_pateckning_while_the_revisionsberattelse_opinion_is_unanswered(self, client: httpx.AsyncClient, signing: ReportVersions) -> None:
    await signing.slot(UUID(VERSION_ID), signed="bankid")
    await pending(signing, REVISOR)
    await signing.confirm_roster(auditor_report_required=True)
    await refused(await record(client, signing, E_SIGNED), signing, "ARSREDOVISNING_PATECKNING_OPINION_MISSING")

  async def test_gives_a_second_revisor_the_pateckning_the_first_one_froze_not_the_profiles(self, client: httpx.AsyncClient, signing: ReportVersions) -> None:
    await signing.slot(UUID(VERSION_ID), signed="paper_original")
    frozen = {"pateckning_opinion": "modified", "pateckning_firm_name": "Revisionsbyrån AB"}
    await signing.slot(UUID(VERSION_ID), "Huvudansvarig revisor", "Rut Revisor", signed="paper_original", **frozen)
    await pending(signing, REVISOR)
    await signing.confirm_roster(auditor_firm_name="Annan byrå AB", auditor_opinion="unmodified")
    res = await record(client, signing, SIGNED)
    assert res.status_code == 200, res.text
    slot = await stored_slot(signing)
    assert (slot["pateckning_opinion"], slot["pateckning_firm_name"]) == ("modified", "Revisionsbyrån AB")

  @pytest.mark.parametrize("body", [SIGNED, {"status": "declined"}])
  async def test_refuses_evidence_by_hand_on_a_slot_a_bankid_signing_request_covers(
    self, client: httpx.AsyncClient, signing: ReportVersions, body: dict[str, Any]
  ) -> None:
    await pending(signing)
    request = await signing.bankid_request(UUID(VERSION_ID), UUID(SIGNATURE_1))
    await refused(await record(client, signing, body), signing, "ARSREDOVISNING_SIGNING_TRACK_MIXED")
    # Cancelled without a signature, the slot is free again.
    await signing.session.execute(text("UPDATE signing_requests SET status = 'cancelled', cancelled_at = now() WHERE id = :id"), {"id": request})
    assert (await record(client, signing, body)).status_code == 200

  async def test_stores_version_bound_signature_evidence(self, client: httpx.AsyncClient, signing: ReportVersions) -> None:
    await pending(signing)
    res = await record(client, signing, SIGNED)
    assert res.status_code == 200, res.text
    assert res.json()["data"]["status"] == "signed"
    assert res.json()["data"]["evidence_reference"] == "archive:A-1"
    # Signed once: neither signed again nor declined.
    again = await record(client, signing, {"status": "declined"})
    assert (again.status_code, again.json()["error"]["code"]) == (409, "SIGNATURE_INVALID_TRANSITION")

  async def test_rejects_a_signature_date_before_the_version_was_finalized(self, client: httpx.AsyncClient, reported: ReportVersions) -> None:
    await reported.add(UUID(VERSION_ID), finalized_at=datetime(2026, 3, 2, 8, tzinfo=UTC))
    await pending(reported)
    await refused(await record(client, reported, SIGNED), reported, "ARSREDOVISNING_SIGNATURE_DATE_INVALID", 400)

  async def test_rejects_a_future_signature_date(self, client: httpx.AsyncClient, signing: ReportVersions) -> None:
    await pending(signing)
    body = {**SIGNED, "signed_at": "2999-03-01T10:00:00.000Z"}
    await refused(await record(client, signing, body), signing, "ARSREDOVISNING_SIGNATURE_DATE_INVALID", 400)

  async def test_delete_returns_401_without_authentication(self, app: FastAPI) -> None:
    assert (await anonymous(app, "DELETE", SIG.format(PERIOD_1, SIGNATURE_1))).status_code == 401

  async def test_delete_returns_409_when_the_signer_is_already_bound_to_a_version(self, client: httpx.AsyncClient, signing: ReportVersions) -> None:
    await pending(signing)
    res = await client.delete(reported_url(signing) + f"/signatures/{SIGNATURE_1}")
    await refused(res, signing, "ARSREDOVISNING_SIGNER_ROSTER_LOCKED")

  async def test_delete_removes_an_unbound_pending_signer(self, client: httpx.AsyncClient, reported: ReportVersions) -> None:
    await reported.slot(None, slot_id=UUID(SIGNATURE_1))
    assert (await client.delete(reported_url(reported) + f"/signatures/{SIGNATURE_1}")).status_code == 204
    assert await reported.slots() == []

  async def test_delete_answers_a_refusal_through_the_session_door(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    # Extra route test: a refused removal's registry code reaches the envelope.
    fake(monkeypatch, "remove_arsredovisning_signatory", returns=Outcome(ok=False, code="CONFLICT"))
    assert (await client.delete(SIG.format(PERIOD_1, SIGNATURE_1))).status_code == 409


# ── versions ─────────────────────────────────────────────────────────────────────────────────────────────────
# The TS mocked buildCanonicalAnnualReport and createAnnualReportVersion, and held the SIE read lease ('lease-1'). Here the
# built model (`built`) is frozen for real; the lease is import_export's, a pass-through (`leased`).


class TestVersions:
  async def test_returns_401_without_authentication(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", AR.format(PERIOD_1) + "/versions")).status_code == 401

  async def test_returns_400_for_an_invalid_action(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format(PERIOD_1) + "/versions", json={"action": "delete"})).status_code == 400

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

  async def test_creates_a_finalized_version_through_the_canonical_model(
    self, client: httpx.AsyncClient, reported: ReportVersions, built: Built, leased: list[str]
  ) -> None:
    await reported.slot(None)
    await reported.confirm_roster()
    res = await client.post(reported_url(reported) + "/versions", json={"action": "finalize"})
    assert res.status_code == 201, res.text
    assert (res.json()["data"]["status"], res.json()["data"]["version_number"]) == ("ready_for_signature", 1)
    assert [slot.version_number for slot in await reported.slots()] == [1]
    assert (built.calls, leased) == ([{"stage": "signing", "undertecknare": None}], ["report_export"])

  @pytest.mark.parametrize("action", ["snapshot", "finalize"])
  async def test_rejects_an_inconsistent_report_before_creating_a_version(
    self, client: httpx.AsyncClient, reported: ReportVersions, built: Built, leased: list[str], action: str
  ) -> None:
    rows = built.model["report"]["resultatrakning"]
    next(row for row in rows if row["label"] == "Årets resultat")["current"] = Decimal(21)
    built.model["validation"] = {"ok": False, "issues": [{"code": "AR-RESULT-MISMATCH", "severity": "error"}]}
    res = await client.post(reported_url(reported) + "/versions", json={"action": action})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ARSREDOVISNING_INCOMPLETE"
    assert res.json()["error"]["details"]["issues"][0]["code"] == "AR-RESULT-MISMATCH"
    assert (await client.get(reported_url(reported) + "/versions")).json()["data"] == []

  async def test_accepts_a_vd_as_the_faststallelseintyg_signer(
    self, client: httpx.AsyncClient, reported: ReportVersions, built: Built, leased: list[str]
  ) -> None:
    await reported.slot(None)
    await reported.confirm_roster()
    signer = {"first_name": "Anna", "last_name": "Andersson", "role": "VD"}
    res = await client.post(reported_url(reported) + "/versions", json={"action": "finalize", "certificate_signer": signer})
    assert res.status_code == 201, res.text
    assert built.calls == [{"stage": "signing", "undertecknare": signer}]

  async def test_answers_201_with_the_frozen_version(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    # Extra route test: a created version answers 201 with it as `data`.
    monkeypatch.setattr(closing, "version_create_schema", lambda: dict)
    fake(monkeypatch, "create_arsredovisning_version", returns=Outcome(ok=True, data={"id": "version-1"}))
    res = await client.post(AR.format(PERIOD_1) + "/versions", json={"action": "finalize"})
    assert res.status_code == 201
    assert res.json() == {"data": {"id": "version-1"}}


# ── narrative ────────────────────────────────────────────────────────────────────────────────────────────────
# The TS queued the period-ownership read, no registrerad submission, the upserted narrative row and the cleared narrative
# confirmation.

NARRATIVE = {"description": "Bolaget bedriver konsultverksamhet."}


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

  async def test_post_returns_400_on_invalid_payload(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format(PERIOD_1) + "/narrative", json={"agm_date": "2026-13-99"})).status_code == 400

  async def test_post_returns_400_for_a_personnummer_shaped_parent_company_org_number(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format(PERIOD_1) + "/narrative", json={"parent_company_org_number": "19850101-1234"})).status_code == 400

  async def test_post_accepts_a_foreign_parent_company_registration_identifier(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    period = await period_of(session, user)
    res = await client.post(AR.format(period) + "/narrative", json={"parent_company_org_number": "CHE-123.456.789"})
    assert res.status_code == 200
    assert res.json()["data"]["parent_company_org_number"] == "CHE-123.456.789"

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

  async def test_post_returns_400_for_a_fractional_or_negative_medelantal_anstallda_override(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format(PERIOD_1) + "/narrative", json={"medelantal_anstallda_override": 1.5})).status_code == 400
    assert (await client.post(AR.format(PERIOD_1) + "/narrative", json={"medelantal_anstallda_override": -1})).status_code == 400

  async def test_post_saves_a_whole_number_medelantal_override_and_lets_null_clear_it(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    period = await period_of(session, user)
    res = await client.post(AR.format(period) + "/narrative", json={"medelantal_anstallda_override": 1})
    assert res.status_code == 200
    assert res.json()["data"]["medelantal_anstallda_override"] == 1
    assert (await client.post(AR.format(period) + "/narrative", json={"medelantal_anstallda_override": None})).status_code == 200

  async def test_post_returns_400_for_a_note_override_on_a_note_that_is_not_editable(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post(AR.format(PERIOD_1) + "/narrative", json={"note_overrides": {"medelantal_anstallda": "Tio anställda."}})
    assert res.status_code == 400

  async def test_post_returns_400_for_a_note_override_longer_than_the_cap(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post(AR.format(PERIOD_1) + "/narrative", json={"note_overrides": {"redovisningsprinciper": "x" * 8001}})
    assert res.status_code == 400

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
    saved = res.json()["data"]
    assert saved["note_overrides"] == {"redovisningsprinciper": "Egen text."}
    assert (saved["omit_kassaflodesanalys"], saved["kassaflodesanalys_omission_confirmed"]) == (True, True)

  @pytest.mark.parametrize("value", ["tkr", 1, None])
  async def test_post_returns_400_when_flerarsoversikt_tkr_is_not_a_boolean(self, client: httpx.AsyncClient, company: UUID, value: Any) -> None:
    assert (await client.post(AR.format(PERIOD_1) + "/narrative", json={"flerarsoversikt_tkr": value})).status_code == 400

  @pytest.mark.parametrize("tkr", [True, False])
  async def test_post_saves_the_choice_to_state_the_flerarsoversikt_in_tkr_and_in_kronor_again(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, tkr: bool
  ) -> None:
    period = await period_of(session, user)
    res = await client.post(AR.format(period) + "/narrative", json={"flerarsoversikt_tkr": tkr})
    assert res.status_code == 200
    assert res.json()["data"]["flerarsoversikt_tkr"] is tkr

  async def test_post_saves_the_texts_in_the_minutes_before_the_flerarsoversikt_tkr_column_exists(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    # The editor sends the choice with every save. Off is what a database without the column holds, so the save goes
    # through without it. The TS queued a PGRST204 ("Could not find the 'flerarsoversikt_tkr' column") for the first
    # upsert and asserted a second upsert without the key; this runs against a schema that has the column,
    # so it pins the save's result only.
    period = await period_of(session, user)
    res = await client.post(AR.format(period) + "/narrative", json={"description": "Ny text.", "flerarsoversikt_tkr": False})
    assert res.status_code == 200
    assert res.json()["data"]["description"] == "Ny text."

  async def test_post_returns_400_when_the_payload_contains_an_unknown_field(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post(AR.format(PERIOD_1) + "/narrative", json={"description": "x", "annual_report_version_id": "forged-version"})
    assert res.status_code == 400

  async def test_post_returns_404_when_the_period_does_not_belong_to_the_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(AR.format("00000000-0000-4000-8000-000000000001") + "/narrative", json={"description": "x"})).status_code == 404

  async def test_post_saves_the_narrative_for_a_closed_locked_period(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    company = await make_company(session, user)
    period = await insert_period(session, company, user.id, "2025-01-01", "2025-12-31", is_closed=True)
    res = await client.post(AR.format(period) + "/narrative", json=NARRATIVE)
    assert res.status_code == 200
    assert res.json()["data"]["description"] == "Bolaget bedriver konsultverksamhet."

  async def test_post_refuses_the_save_once_the_arsredovisning_is_registered_at_bolagsverket(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User
  ) -> None:
    # One that ended without registration does not freeze the text.
    period = await period_of(session, user)
    company = await session.scalar(text("SELECT company_id FROM fiscal_periods WHERE id = :p"), {"p": period})
    for status, answer in (("avslutad", 200), ("registrerad", 409)):
      submission = ArsredovisningSubmission(
        company_id=company, user_id=user.id, fiscal_period_id=period, taxonomy_version="2024-09-12", entry_point="k2-ab-risbs-2024-09-12", status=status
      )
      session.add(submission)
      await session.flush()
      res = await client.post(AR.format(period) + "/narrative", json={"description": "x"})
      assert res.status_code == answer, res.text
    assert res.json()["error"]["code"] == "ARSREDOVISNING_REGISTERED"

  async def test_post_answers_a_refused_save_through_the_session_door(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    # Extra route test: the refusal's registry code reaches the envelope.
    monkeypatch.setattr(closing, "narrative_update_schema", lambda: dict)
    fake(monkeypatch, "update_arsredovisning_narrative", returns=Outcome(ok=False, code="ARSREDOVISNING_REGISTERED"))
    res = await client.post(AR.format(PERIOD_1) + "/narrative", json=NARRATIVE)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ARSREDOVISNING_REGISTERED"


# ── ixbrl and ixbrl/validate ─────────────────────────────────────────────────────────────────────────────────


def pass_lease(monkeypatch: pytest.MonkeyPatch) -> None:
  async def lease(session: Any, company_id: Any, purpose: str, fn: Any) -> Any:
    return await fn()

  monkeypatch.setattr("api.sie.service.with_sie_period_read", lease)


def fake_ixbrl(monkeypatch: pytest.MonkeyPatch, *, generation_error: Exception | None = None, input_error: Exception | None = None) -> None:
  """The file service's own dependencies: an iXBRL input, its rules without a finding, a small document, and the SIE read
  lease (import_export's) as a pass-through."""
  pass_lease(monkeypatch)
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

  @pytest.mark.needs_stub("api.reports.service.generate_trial_balance")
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

  async def test_validate_returns_ok_with_no_errors_for_the_happy_path_fixture(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    pass_lease(monkeypatch)
    fake(monkeypatch, "build_ixbrl_input", returns=make_input())
    period = await period_of(session, user)
    res = await client.get(AR.format(period) + "/ixbrl/validate")
    assert res.status_code == 200
    assert res.json()["data"]["ok"] is True
    assert res.json()["data"]["error_count"] == 0
    assert res.json()["data"]["generated_bytes"] > 10_000
    assert res.json()["data"]["entry_point"] == "k2-ab-risbs-2024-09-12"

  async def test_validate_reports_rule_violations_as_issues_without_failing_the_request(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    pass_lease(monkeypatch)
    broken = make_input()
    broken["underskrifter"]["signers"] = []
    set_total(broken, "tillgangar", 1)
    fake(monkeypatch, "build_ixbrl_input", returns=broken)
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


class LiveExport:
  """What a live export builds and renders, each step noted with the number of read leases the database then holds."""

  def __init__(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.steps, self.expires = session, list[tuple[str, int]](), False
    model = {"report": {"accounting_framework": "k2", "fiscal_period": {"period_end": "2025-12-31"}}, "profile": dict.fromkeys(PATECKNING)}

    async def build(*_args: Any, **_options: Any) -> Any:
      await self.step("build")
      return model

    async def build_input(*_args: Any, **_options: Any) -> Any:
      await self.step("build")
      return {"period": {"end": "2025-12-31"}}

    async def render(*_args: Any) -> bytes:
      await self.step("render")
      if self.expires:
        await session.execute(text("UPDATE sie_period_read_leases SET expires_at = now() - interval '1 minute'"))
      return b"annual PDF"

    monkeypatch.setattr(closing, "build_canonical_annual_report", build)
    monkeypatch.setattr(closing, "build_ixbrl_input", build_input)
    monkeypatch.setattr(closing, "generate_ixbrl_document", lambda _input: {"xhtml": "<html>annual report</html>", "warnings": []})
    monkeypatch.setattr(file_service, "_render_pdf", render)

  async def leases(self) -> int:
    return await self.session.scalar(text("SELECT count(*) FROM sie_period_read_leases")) or 0

  async def step(self, name: str) -> None:
    self.steps.append((name, await self.leases()))


PATECKNING = ("auditor_report_required", "auditor_firm_name", "auditor_opinion")


@pytest.fixture
def live_export(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> LiveExport:
  return LiveExport(session, monkeypatch)


class TestExportReadHolds:
  @pytest.mark.parametrize("path", ["pdf", "pdf?version=", "ixbrl", "ixbrl?download=1"])
  async def test_refuses_a_live_export_while_an_import_holds_the_ledger(
    self, client: httpx.AsyncClient, session: AsyncSession, reported: ReportVersions, live_export: LiveExport, path: str
  ) -> None:
    held = {"u": reported.seeded.user_id, "c": reported.seeded.company_id, "p": reported.seeded.fiscal_period_id}
    await session.execute(
      text("""WITH held AS (INSERT INTO sie_imports (user_id, company_id, filename, file_hash, sie_type, status)
                            VALUES (:u, :c, 'held.se', 'held', 4, 'completed') RETURNING id)
              UPDATE fiscal_periods SET import_hold = held.id FROM held WHERE fiscal_periods.id = :p"""),
      held,
    )
    assert (await client.get(reported_url(reported) + "/" + path)).status_code == 409
    assert live_export.steps == []

  @pytest.mark.parametrize(("path", "steps"), [("pdf", ["build", "render"]), ("ixbrl?download=1", ["build"])])
  async def test_holds_the_lease_through_build_and_render(
    self, client: httpx.AsyncClient, reported: ReportVersions, live_export: LiveExport, path: str, steps: list[str]
  ) -> None:
    res = await client.get(reported_url(reported) + "/" + path)
    assert res.status_code == 200, res.text
    assert live_export.steps == [(step, 1) for step in steps]
    assert await live_export.leases() == 0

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

  @pytest.mark.parametrize("action", ["snapshot", "finalize"])
  async def test_blocks_a_version_freeze_before_building_or_persisting(
    self, client: httpx.AsyncClient, reported: ReportVersions, built: Built, monkeypatch: pytest.MonkeyPatch, action: str
  ) -> None:
    async def held(*_args: Any) -> Any:
      raise RpcError("SIE import in progress", "CONFLICT")

    monkeypatch.setattr("api.sie.service.with_sie_period_read", held)
    assert (await client.post(reported_url(reported) + "/versions", json={"action": action})).status_code == 409
    assert built.calls == []
    assert (await client.get(reported_url(reported) + "/versions")).json()["data"] == []

  @pytest.mark.parametrize("action", ["snapshot", "finalize"])
  async def test_verifies_the_complete_read_before_persisting_a_frozen_version(
    self, client: httpx.AsyncClient, reported: ReportVersions, built: Built, monkeypatch: pytest.MonkeyPatch, action: str
  ) -> None:
    async def lease(session: AsyncSession, _company_id: Any, _purpose: str, read: Any) -> Any:
      model = await read()
      assert await session.scalar(text("SELECT count(*) FROM annual_report_versions")) == 0
      return model

    monkeypatch.setattr("api.sie.service.with_sie_period_read", lease)
    await reported.slot(None)
    await reported.confirm_roster()
    assert (await client.post(reported_url(reported) + "/versions", json={"action": action})).status_code == 201

  @pytest.mark.parametrize("action", ["snapshot", "finalize"])
  async def test_never_persists_a_version_when_the_model_read_outlives_its_lease(
    self, client: httpx.AsyncClient, reported: ReportVersions, built: Built, monkeypatch: pytest.MonkeyPatch, action: str
  ) -> None:
    async def expired(_session: Any, _company_id: Any, _purpose: str, read: Any) -> Any:
      await read()
      raise RpcError("SIE import in progress", "CONFLICT")

    monkeypatch.setattr("api.sie.service.with_sie_period_read", expired)
    assert (await client.post(reported_url(reported) + "/versions", json={"action": action})).status_code == 409
    assert len(built.calls) == 1
    assert (await client.get(reported_url(reported) + "/versions")).json()["data"] == []

  async def test_does_not_return_a_rendered_pdf_if_the_lease_expires_during_generation(
    self, client: httpx.AsyncClient, reported: ReportVersions, live_export: LiveExport
  ) -> None:
    live_export.expires = True
    res = await client.get(reported_url(reported) + "/pdf")
    assert live_export.steps == [("build", 1), ("render", 1)]
    assert res.status_code == 500
    assert "application/pdf" not in res.headers["content-type"]
    assert await live_export.leases() == 0
