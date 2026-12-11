"""Ports of the Arkiv document routes' tests under src/app/api/documents/[id]/: admission (6), classification (6),
detach (5), extraction (3), extraction/fields (5), links (5), links/[linkId] (1), pipeline (5) and text (3).

The routes run for real against the migrated database. arkiv's flag is `arkiv_fake` (conftest): the TS tests set
ARKIV_COMPANY_IDS / ARKIV_BRAIN_COMPANY_IDS, here `arkiv_fake.brain` decides. The classifier and the job queue are
real (the TS mocked recordHumanClassification and enqueueDocumentJob), so the cases assert the rows they write. The
detach RPC is ported (repository.detach_underlag_duplicate) and runs for real; its 42501 and unexpected-failure
branches are reached by replacing it, as the TS mocked the RPC.
"""

import time
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.ai.call_limit import current_ai_deadline
from api.arkiv import service as arkiv
from api.bookkeeping import service as bookkeeping
from api.documents import repository
from api.documents import service as documents_service
from api.events import bus
from api.settings import settings
from api.tests.documents.conftest import ArkivFake, anonymous, insert_doc, insert_page, make_viewer, row, rows, seed
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def quiet_bus(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  """document.classified's subscribers belong to the invoice inbox (purchasing); the cases record the emit only."""
  events: list[Any] = []

  async def emit(event: Any, *, session: Any) -> None:
    events.append(event)

  monkeypatch.setattr(bus.event_bus, "emit", emit)
  return events


async def jobs(session: AsyncSession, document_id: UUID) -> list[tuple[str, str]]:
  return [(r["kind"], r["status"]) for r in await rows(session, "SELECT kind, status FROM document_jobs WHERE document_id = :d ORDER BY kind", d=document_id)]


async def current_classification(session: AsyncSession, document_id: UUID) -> dict[str, Any] | None:
  return await row(session, "SELECT * FROM document_classifications WHERE document_id = :d AND is_current", d=document_id)


# ── admission ───────────────────────────────────────────────────────────────────────────────────────────────────


class Deleter:
  def __init__(self) -> None:
    self.calls: list[tuple[Any, str]] = []

  async def __call__(self, session: Any, company_id: Any, document_id: str) -> dict[str, Any]:
    self.calls.append((company_id, document_id))
    return {"ok": True, "document": {"id": document_id, "file_name": "semester.jpg"}}


class TestAdmission:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, tenant: Seeded) -> None:
    res = await anonymous(app, "POST", f"/documents/{uuid4()}/admission", json={"decision": "admit"})
    assert res.status_code == 401

  async def test_returns_400_for_a_bad_body(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    res = await client.post(f"/documents/{uuid4()}/admission", json={"decision": "maybe"})
    assert res.status_code == 400

  async def test_returns_404_for_a_document_outside_the_company_and_409_when_it_is_already_admitted(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    other = await seed(session, name="Annat AB")
    foreign = await insert_doc(session, other, admission_state="held")
    assert (await client.post(f"/documents/{foreign}/admission", json={"decision": "admit"})).status_code == 404
    admitted = await insert_doc(session, tenant, admission_state="admitted", doc_type="receipt", file_name="a.pdf")
    res = await client.post(f"/documents/{admitted}/admission", json={"decision": "admit"})
    assert (res.status_code, res.json()) == (409, {"error": "Dokumentet är redan antaget."})

  async def test_admits_a_held_document_as_a_human_decision_keeping_the_model_type(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    doc = await insert_doc(session, tenant, admission_state="held", doc_type="receipt", file_name="a.jpg")
    res = await client.post(f"/documents/{doc}/admission", json={"decision": "admit", "reason": "Lunch med kund"})
    assert res.status_code == 200
    assert res.json()["data"] == {"document_id": str(doc), "decision": "admit", "doc_type": "receipt"}
    classification = await current_classification(session, doc)
    assert classification is not None
    assert (classification["decided_by"], classification["decided_by_user_id"], classification["doc_type"], classification["relevance"]) == (
      "human",
      tenant.user_id,
      "receipt",
      "relevant",
    )
    assert classification["relevance_reason"] == "Lunch med kund"
    assert await jobs(session, doc) == [("extract", "queued")]

  async def test_discards_a_held_document_through_the_guarded_delete(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    deleter = Deleter()
    monkeypatch.setattr(bookkeeping, "delete_document", deleter)
    doc = await insert_doc(session, tenant, admission_state="held", file_name="semester.jpg")
    res = await client.post(f"/documents/{doc}/admission", json={"decision": "discard"})
    assert res.status_code == 200
    assert res.json()["data"] == {"document_id": str(doc), "decision": "discard"}
    assert deleter.calls == [(tenant.company_id, str(doc))]
    assert await current_classification(session, doc) is None
    assert await jobs(session, doc) == []

  async def test_returns_403_for_a_read_only_member_and_records_nothing(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    doc = await insert_doc(session, tenant, admission_state="held")
    await make_viewer(session, tenant)
    assert (await client.post(f"/documents/{doc}/admission", json={"decision": "admit"})).status_code == 403
    assert await current_classification(session, doc) is None


# ── classification ──────────────────────────────────────────────────────────────────────────────────────────────


class Withdrawer:
  def __init__(self) -> None:
    self.calls: list[tuple[str, str, str]] = []
    self.answers: list[arkiv.WithdrawOutcome] = []

  async def __call__(self, session: Any, document_id: str, new_doc_type: str, reason: str) -> arkiv.WithdrawOutcome:
    self.calls.append((document_id, new_doc_type, reason))
    return self.answers.pop(0) if self.answers else arkiv.WithdrawOutcome(status="skipped", reason="no_agreement")


@pytest.fixture
def withdraw(monkeypatch: pytest.MonkeyPatch) -> Withdrawer:
  fake = Withdrawer()
  monkeypatch.setattr(arkiv, "withdraw_derived_agreement", fake)
  return fake


class TestClassification:
  async def test_returns_401_when_the_caller_is_not_signed_in_and_records_nothing(
    self, app: FastAPI, tenant: Seeded, session: AsyncSession, withdraw: Withdrawer
  ) -> None:
    doc = await insert_doc(session, tenant)
    assert (await anonymous(app, "POST", f"/documents/{doc}/classification", json={"doc_type": "minutes.board"})).status_code == 401
    assert await current_classification(session, doc) is None

  async def test_rejects_a_type_outside_the_taxonomy(self, client: httpx.AsyncClient, tenant: Seeded, arkiv_fake: ArkivFake, withdraw: Withdrawer) -> None:
    arkiv_fake.brain = True
    assert (await client.post(f"/documents/{uuid4()}/classification", json={"doc_type": "spaceship"})).status_code == 400

  async def test_records_the_persons_type_as_the_current_classification(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, arkiv_fake: ArkivFake, withdraw: Withdrawer
  ) -> None:
    arkiv_fake.brain = True
    doc = await insert_doc(session, tenant)
    res = await client.post(f"/documents/{doc}/classification", json={"doc_type": "agreement.loan"})
    assert res.status_code == 200
    assert res.json()["data"] == {"document_id": str(doc), "doc_type": "agreement.loan"}
    classification = await current_classification(session, doc)
    assert classification is not None and (classification["doc_type"], classification["decided_by"], classification["relevance"]) == (
      "agreement.loan",
      "human",
      "relevant",
    )
    assert await jobs(session, doc) == [("extract", "queued")]

  async def test_keeps_the_type_but_queues_no_extraction_for_a_company_outside_the_brain_rollout(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, arkiv_fake: ArkivFake, withdraw: Withdrawer
  ) -> None:
    arkiv_fake.brain = False
    doc = await insert_doc(session, tenant)
    assert (await client.post(f"/documents/{doc}/classification", json={"doc_type": "agreement.loan"})).status_code == 200
    classification = await current_classification(session, doc)
    assert classification is not None and classification["doc_type"] == "agreement.loan"
    assert await jobs(session, doc) == []

  async def test_withdraws_what_the_old_type_derived_before_re_extracting_and_refuses_to_save_half_a_correction(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, arkiv_fake: ArkivFake, withdraw: Withdrawer
  ) -> None:
    arkiv_fake.brain = True
    doc = await insert_doc(session, tenant)
    withdraw.answers = [arkiv.WithdrawOutcome(status="withdrawn", agreement_id="agr-1", facts=7, deadlines=1)]
    assert (await client.post(f"/documents/{doc}/classification", json={"doc_type": "supplier_invoice"})).status_code == 200
    assert withdraw.calls[0][:2] == (str(doc), "supplier_invoice") and "supplier_invoice" in withdraw.calls[0][2]
    assert await jobs(session, doc) == [("extract", "queued")]

    other = await insert_doc(session, tenant, file_name="b.pdf")
    withdraw.answers = [arkiv.WithdrawOutcome(status="error", reason="agreement delete failed: boom")]
    res = await client.post(f"/documents/{other}/classification", json={"doc_type": "supplier_invoice"})
    assert (res.status_code, res.json()) == (500, {"error": "agreement delete failed: boom"})
    # The old type stays: nothing was saved before the withdrawal succeeded.
    assert await current_classification(session, other) is None
    assert await jobs(session, other) == []

  async def test_returns_404_for_a_document_that_is_not_the_companys(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, withdraw: Withdrawer
  ) -> None:
    other = await seed(session, name="Annat AB")
    foreign = await insert_doc(session, other)
    assert (await client.post(f"/documents/{foreign}/classification", json={"doc_type": "receipt"})).status_code == 404
    assert await current_classification(session, foreign) is None
    assert withdraw.calls == []

  async def test_returns_403_for_a_read_only_member_and_records_nothing(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, withdraw: Withdrawer
  ) -> None:
    doc = await insert_doc(session, tenant)
    await make_viewer(session, tenant)
    assert (await client.post(f"/documents/{doc}/classification", json={"doc_type": "receipt"})).status_code == 403
    assert await current_classification(session, doc) is None

  async def test_answers_a_failed_insert_with_the_postgres_message_only(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, withdraw: Withdrawer
  ) -> None:
    """Port case: the 500 body carries `error.message` as the TS did, never SQLAlchemy's statement dump."""
    doc = await insert_doc(session, tenant)
    await session.execute(
      text("""
        CREATE FUNCTION pg_temp.refuse_classification() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'forced insert failure'; END $$
      """)
    )
    await session.execute(
      text("CREATE TRIGGER refuse_classification BEFORE INSERT ON document_classifications FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse_classification()")
    )
    res = await client.post(f"/documents/{doc}/classification", json={"doc_type": "receipt"})
    assert res.status_code == 500
    assert res.json() == {"error": "insert failed: forced insert failure"}
    held = await insert_doc(session, tenant, admission_state="held", doc_type="receipt", file_name="b.jpg")
    admit = await client.post(f"/documents/{held}/admission", json={"decision": "admit"})
    assert (admit.status_code, admit.json()) == (500, {"error": "insert failed: forced insert failure"})


# ── detach ──────────────────────────────────────────────────────────────────────────────────────────────────────


async def anchored_twins(session: AsyncSession, tenant: Seeded, *, same_bytes: bool = True, voucher_number: int = 1) -> tuple[UUID, UUID, UUID]:
  entry = await insert_posted_journal_entry(
    session, tenant, voucher_number=voucher_number, lines=(Line("1930", debit_amount=100), Line("3001", credit_amount=100))
  )
  first = await insert_doc(session, tenant, journal_entry_id=entry, sha256_hash="a" * 64)
  second = await insert_doc(session, tenant, journal_entry_id=entry, sha256_hash="a" * 64 if same_bytes else "b" * 64, file_name="kopia.pdf")
  return entry, first, second


class TestDetach:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, tenant: Seeded) -> None:
    assert (await anonymous(app, "POST", f"/documents/{uuid4()}/detach")).status_code == 401

  async def test_passes_rule_violations_through_as_409_with_the_swedish_message(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    entry = await insert_posted_journal_entry(session, tenant, voucher_number=1)
    only = await insert_doc(session, tenant, journal_entry_id=entry)
    res = await client.post(f"/documents/{only}/detach")
    assert res.status_code == 409
    assert "sista underlaget" in res.json()["error"]
    _entry, first, _second = await anchored_twins(session, tenant, same_bytes=False, voucher_number=2)
    res = await client.post(f"/documents/{first}/detach")
    assert (res.status_code, "inte en dubblett" in res.json()["error"]) == (409, True)

  async def test_maps_the_tenant_guard_42501_to_403(self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    async def guard(*_: Any) -> dict[str, Any]:
      raise repository.RpcError(f"unauthorized: caller is not a member of company {tenant.company_id}", "42501")

    monkeypatch.setattr(repository, "detach_underlag_duplicate", guard)
    res = await client.post(f"/documents/{uuid4()}/detach")
    assert (res.status_code, res.json()) == (403, {"error": "Du saknar behörighet att ändra underlag i det här företaget."})

  async def test_returns_500_on_unexpected_rpc_failure(self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    async def timeout(*_: Any) -> dict[str, Any]:
      raise repository.RpcError("canceling statement due to statement timeout", "57014")

    monkeypatch.setattr(repository, "detach_underlag_duplicate", timeout)
    res = await client.post(f"/documents/{uuid4()}/detach")
    assert (res.status_code, res.json()) == (500, {"error": "Underlaget kunde inte kopplas bort"})

  async def test_detaches_the_duplicate_and_returns_the_rpc_result(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    entry, first, second = await anchored_twins(session, tenant)
    res = await client.post(f"/documents/{first}/detach")
    assert res.status_code == 200
    assert res.json()["data"] == {"detached": True, "document_id": str(first), "journal_entry_id": str(entry), "remaining_documents": 1}
    assert (await row(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :d", d=first)) == {"journal_entry_id": None}
    assert (await row(session, "SELECT journal_entry_id FROM document_attachments WHERE id = :d", d=second)) == {"journal_entry_id": entry}
    audit = await rows(
      session,
      "SELECT description FROM audit_log WHERE record_id = :d AND description LIKE 'Dubblett-underlag%'",
      d=first,
    )
    assert len(audit) == 1


# ── extraction ──────────────────────────────────────────────────────────────────────────────────────────────────


async def insert_extraction(session: AsyncSession, tenant: Seeded, document_id: UUID, *, is_current: bool = True) -> UUID:
  await session.execute(
    text("""
      INSERT INTO extraction_schemas (schema_type, version, json_schema, field_kinds)
      VALUES ('agreement.loan', 1, '{}', '{}') ON CONFLICT DO NOTHING
    """)
  )
  agent = (
    await session.execute(
      text("INSERT INTO agents (kind, name, version) VALUES ('software', :n, '1') RETURNING id"),
      {"n": f"arkiv.extract.{uuid4()}"},
    )
  ).scalar_one()
  activity = (
    await session.execute(
      text("""
        INSERT INTO activities (company_id, document_id, agent_id, kind, started_at, ended_at, outcome)
        VALUES (:c, :d, :a, 'extract', now(), now(), 'settled') RETURNING id
      """),
      {"c": tenant.company_id, "d": document_id, "a": agent},
    )
  ).scalar_one()
  return (
    await session.execute(
      text("""
        INSERT INTO document_extractions
          (company_id, document_id, activity_id, schema_type, schema_version, pass, payload, review_fields, is_current)
        VALUES (:c, :d, :a, 'agreement.loan', 1, 'consensus', CAST(:p AS jsonb), ARRAY['interest_rate'], :cur)
        RETURNING id
      """),
      {"c": tenant.company_id, "d": document_id, "a": activity, "p": '{"principal": {"value": 1000000}}', "cur": is_current},
    )
  ).scalar_one()


class TestExtraction:
  async def test_answers_no_reading_200_null_outside_the_rollout_without_a_read(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, arkiv_fake: ArkivFake
  ) -> None:
    arkiv_fake.brain = False
    doc = await insert_doc(session, tenant)
    # A current record is there; outside the rollout the route never reads it.
    await insert_extraction(session, tenant, doc)
    res = await client.get(f"/documents/{doc}/extraction")
    assert (res.status_code, res.json()) == (200, {"data": None})

  async def test_answers_no_reading_before_the_first_extraction_and_reads_only_the_companys_current_record(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, arkiv_fake: ArkivFake
  ) -> None:
    arkiv_fake.brain = True
    doc = await insert_doc(session, tenant)
    res = await client.get(f"/documents/{doc}/extraction")
    assert (res.status_code, res.json()) == (200, {"data": None})
    await insert_extraction(session, tenant, doc, is_current=False)
    assert (await client.get(f"/documents/{doc}/extraction")).json() == {"data": None}
    other = await seed(session, name="Annat AB")
    foreign = await insert_doc(session, other)
    await insert_extraction(session, other, foreign)
    assert (await client.get(f"/documents/{foreign}/extraction")).json() == {"data": None}

  async def test_returns_the_current_record_with_the_schemas_field_definitions(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, arkiv_fake: ArkivFake
  ) -> None:
    arkiv_fake.brain = True
    doc = await insert_doc(session, tenant)
    extraction_id = await insert_extraction(session, tenant, doc)
    res = await client.get(f"/documents/{doc}/extraction")
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["extraction_id"], data["review_fields"]) == (str(extraction_id), ["interest_rate"])
    assert "id" not in data
    assert "principal" in [f["name"] for f in data["fields"]]
    assert list(data)[:2] == ["extraction_id", "document_id"] and list(data)[-1] == "fields"


class FieldRecorder:
  def __init__(self) -> None:
    self.calls: list[tuple[str, Any, dict[str, Any]]] = []
    self.outcome: dict[str, Any] = {}

  async def __call__(self, session: Any, document_id: str, user_id: Any, fields: dict[str, Any]) -> dict[str, Any]:
    self.calls.append((document_id, user_id, fields))
    return self.outcome


@pytest.fixture
def settle(monkeypatch: pytest.MonkeyPatch, arkiv_fake: ArkivFake) -> FieldRecorder:
  from api.tests.documents.conftest import fake_while_stubbed

  arkiv_fake.brain = True
  recorder = FieldRecorder()
  monkeypatch.setattr(documents_service, "record_human_fields", recorder)
  # agreementKindFor / hasFactPredicates (arkiv), as derive.ts and predicates.ts answer for these schema types.
  fake_while_stubbed(monkeypatch, arkiv, "agreement_kind_for", lambda t: "loan" if t == "agreement.loan" else None, "x")
  fake_while_stubbed(monkeypatch, arkiv, "has_fact_predicates", lambda t: t == "agreement.loan", "x")
  return recorder


class TestExtractionFields:
  async def test_answers_401_without_a_session_and_records_nothing(self, app: FastAPI, tenant: Seeded, settle: FieldRecorder) -> None:
    assert (await anonymous(app, "POST", f"/documents/{uuid4()}/extraction/fields", json={"fields": {"interest_rate": 11.1}})).status_code == 401
    assert settle.calls == []

  async def test_is_403_for_a_viewer_and_records_nothing(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, settle: FieldRecorder) -> None:
    doc = await insert_doc(session, tenant)
    await make_viewer(session, tenant)
    assert (await client.post(f"/documents/{doc}/extraction/fields", json={"fields": {"interest_rate": 11.1}})).status_code == 403
    assert settle.calls == []
    assert await jobs(session, doc) == []

  async def test_rejects_an_empty_field_map_and_values_that_are_not_scalars(self, client: httpx.AsyncClient, tenant: Seeded, settle: FieldRecorder) -> None:
    assert (await client.post(f"/documents/{uuid4()}/extraction/fields", json={"fields": {}})).status_code == 400
    assert (await client.post(f"/documents/{uuid4()}/extraction/fields", json={"fields": {"principal": {"nested": True}}})).status_code == 400

  async def test_returns_404_for_a_document_that_is_not_the_companys(self, client: httpx.AsyncClient, tenant: Seeded, settle: FieldRecorder) -> None:
    assert (await client.post(f"/documents/{uuid4()}/extraction/fields", json={"fields": {"interest_rate": 11.1}})).status_code == 404
    assert settle.calls == []

  async def test_records_a_members_values_on_top_of_the_current_record(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, settle: FieldRecorder
  ) -> None:
    doc = await insert_doc(session, tenant)
    settle.outcome = {"status": "extracted", "extractionId": "ext-2", "schemaType": "agreement.loan", "reviewFields": []}
    res = await client.post(f"/documents/{doc}/extraction/fields", json={"fields": {"interest_rate": "11,10", "security": None}})
    assert (res.status_code, res.json()) == (200, {"data": {"document_id": str(doc), "extraction_id": "ext-2", "review_fields": []}})
    assert settle.calls == [(str(doc), tenant.user_id, {"interest_rate": "11,10", "security": None})]
    assert await jobs(session, doc) == [("derive", "queued")]

  async def test_does_not_queue_a_derivation_for_a_record_without_facts_or_an_agreement(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, settle: FieldRecorder
  ) -> None:
    doc = await insert_doc(session, tenant)
    settle.outcome = {"status": "extracted", "extractionId": "ext-3", "schemaType": "generic", "reviewFields": []}
    assert (await client.post(f"/documents/{doc}/extraction/fields", json={"fields": {"key_terms": None}})).status_code == 200
    assert await jobs(session, doc) == []

  async def test_answers_404_without_a_record_400_for_a_field_outside_the_schema_and_500_without_internals(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, settle: FieldRecorder
  ) -> None:
    doc = await insert_doc(session, tenant)
    settle.outcome = {"status": "skipped", "reason": "no_extraction"}
    assert (await client.post(f"/documents/{doc}/extraction/fields", json={"fields": {"interest_rate": 11.1}})).status_code == 404
    settle.outcome = {"status": "skipped", "reason": "unknown_fields"}
    assert (await client.post(f"/documents/{doc}/extraction/fields", json={"fields": {"shoe_size": 44}})).status_code == 400
    settle.outcome = {"status": "error", "reason": "extraction save failed: permission denied"}
    res = await client.post(f"/documents/{doc}/extraction/fields", json={"fields": {"interest_rate": 11.1}})
    assert res.status_code == 500
    assert "permission denied" not in res.text


# ── links ───────────────────────────────────────────────────────────────────────────────────────────────────────


class Linker:
  def __init__(self) -> None:
    self.calls: list[dict[str, Any]] = []
    self.answer = arkiv.LinkByPersonResult(id="link-1")

  async def __call__(self, session: Any, **kwargs: Any) -> arkiv.LinkByPersonResult:
    self.calls.append(kwargs)
    return self.answer


@pytest.fixture
def linker(monkeypatch: pytest.MonkeyPatch) -> Linker:
  fake = Linker()
  monkeypatch.setattr(arkiv, "link_by_person", fake)
  return fake


async def insert_asset(session: AsyncSession, tenant: Seeded) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO assets
          (company_id, user_id, name, category, acquisition_date, acquisition_cost, useful_life_months,
           bas_asset_account, bas_accumulated_account, bas_expense_account)
        VALUES (:c, :u, 'Bil', 'vehicle', '2026-01-01', 100000, 60, '1240', '1249', '7832')
        RETURNING id
      """),
      {"c": tenant.company_id, "u": tenant.user_id},
    )
  ).scalar_one()


class TestLinks:
  async def test_lists_the_live_links(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    doc = await insert_doc(session, tenant)
    asset = await insert_asset(session, tenant)
    for retired in (False, True):
      await session.execute(
        text("""
          INSERT INTO document_links (company_id, document_id, target_kind, asset_id, basis, method, retired_at)
          VALUES (:c, :d, 'asset', :a, 'proven', 'person', CASE WHEN :r THEN now() END)
        """),
        {"c": tenant.company_id, "d": doc, "a": asset, "r": retired},
      )
    res = await client.get(f"/documents/{doc}/links")
    assert res.status_code == 200
    data = res.json()["data"]
    assert len(data) == 1
    assert list(data[0]) == ["id", "target_kind", "target_id", "basis", "method", "confidence", "created_at"]

  async def test_port_shows_none_of_another_companys_links(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:

    other = await seed(session, name="Annat AB")
    foreign = await insert_doc(session, other)
    asset = await insert_asset(session, other)
    await session.execute(
      text("""
        INSERT INTO document_links (company_id, document_id, target_kind, asset_id, basis, method)
        VALUES (:c, :d, 'asset', :a, 'proven', 'person')
      """),
      {"c": other.company_id, "d": foreign, "a": asset},
    )
    res = await client.get(f"/documents/{foreign}/links")
    # As the TS: the list is filtered on the active company, so another company's document lists nothing.
    assert (res.status_code, res.json()) == (200, {"data": []})

  async def test_rejects_an_unknown_kind_or_a_malformed_id(self, client: httpx.AsyncClient, tenant: Seeded, linker: Linker) -> None:
    asset = str(uuid4())
    assert (await client.post(f"/documents/{uuid4()}/links", json={"target_kind": "invoice", "target_id": asset})).status_code == 400
    assert (await client.post(f"/documents/{uuid4()}/links", json={"target_kind": "asset", "target_id": "nope"})).status_code == 400

  async def test_is_404_when_the_document_or_the_target_is_not_the_companys(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, linker: Linker
  ) -> None:
    asset = await insert_asset(session, tenant)
    assert (await client.post(f"/documents/{uuid4()}/links", json={"target_kind": "asset", "target_id": str(asset)})).status_code == 404
    doc = await insert_doc(session, tenant)
    assert (await client.post(f"/documents/{doc}/links", json={"target_kind": "asset", "target_id": str(uuid4())})).status_code == 404
    assert linker.calls == []

  async def test_creates_a_proven_person_link_and_answers_409_for_a_duplicate(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, linker: Linker
  ) -> None:
    doc = await insert_doc(session, tenant)
    asset = str(await insert_asset(session, tenant))
    res = await client.post(f"/documents/{doc}/links", json={"target_kind": "asset", "target_id": asset})
    assert (res.status_code, res.json()) == (201, {"data": {"id": "link-1", "document_id": str(doc), "target_kind": "asset", "target_id": asset}})
    assert linker.calls == [
      {"company_id": str(tenant.company_id), "document_id": str(doc), "user_id": str(tenant.user_id), "target_kind": "asset", "target_id": asset}
    ]
    linker.answer = arkiv.LinkByPersonResult(conflict=True)
    assert (await client.post(f"/documents/{doc}/links", json={"target_kind": "asset", "target_id": asset})).status_code == 409

  async def test_only_links_live_parties(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, linker: Linker) -> None:
    doc = await insert_doc(session, tenant)
    live, merged = uuid4(), uuid4()
    for party_id, merged_into in ((live, None), (merged, live)):
      await session.execute(
        text("INSERT INTO parties (id, company_id, user_id, display_name, merged_into) VALUES (:id, :c, :u, 'Part', :m)"),
        {"id": party_id, "c": tenant.company_id, "u": tenant.user_id, "m": merged_into},
      )
    assert (await client.post(f"/documents/{doc}/links", json={"target_kind": "party", "target_id": str(merged)})).status_code == 404
    assert (await client.post(f"/documents/{doc}/links", json={"target_kind": "party", "target_id": str(live)})).status_code == 201


class TestRetireLink:
  async def test_retires_a_live_link_of_the_companys_document_and_answers_404_when_none_is_live(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    doc = await insert_doc(session, tenant)
    asset = await insert_asset(session, tenant)
    link = (
      await session.execute(
        text("""
          INSERT INTO document_links (company_id, document_id, target_kind, asset_id, basis, method)
          VALUES (:c, :d, 'asset', :a, 'proven', 'person') RETURNING id
        """),
        {"c": tenant.company_id, "d": doc, "a": asset},
      )
    ).scalar_one()
    res = await client.delete(f"/documents/{doc}/links/{link}")
    assert (res.status_code, res.json()) == (200, {"data": {"id": str(link), "retired": True}})
    retired = await row(session, "SELECT retired_at, retired_reason FROM document_links WHERE id = :l", l=link)
    assert retired is not None and retired["retired_at"] is not None
    assert retired["retired_reason"] == f"retired by person {tenant.user_id}"
    assert (await client.delete(f"/documents/{doc}/links/{link}")).status_code == 404


# ── pipeline and text ───────────────────────────────────────────────────────────────────────────────────────────


class Runner:
  def __init__(self) -> None:
    self.calls: list[tuple[str, str]] = []
    self.model_stops: list[float | None] = []

  async def __call__(self, session: Any, document_id: str, worker: str) -> None:
    self.calls.append((document_id, worker))
    self.model_stops.append(current_ai_deadline())


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch) -> Runner:
  from api.tests.documents.conftest import fake_while_stubbed

  fake = Runner()
  monkeypatch.setattr(documents_service, "run_document_job_for", fake)

  # documentTitle (arkiv/documents/title.ts) while it is a stub: the agreement's title, a receipt's merchant, else the
  # file stem, as the three titles the TS cases read.
  def title(*, doc_type: str | None, file_name: str, payload: Any, agreement_title: str | None = None) -> str:
    if agreement_title:
      return agreement_title
    merchant = (payload or {}).get("merchant_name", {}).get("normalized") if isinstance(payload, dict) else None
    if doc_type == "receipt" and merchant:
      return f"Kvitto {merchant}"
    return file_name.rsplit(".", 1)[0]

  fake_while_stubbed(monkeypatch, arkiv, "document_title", title)
  return fake


async def insert_job(session: AsyncSession, tenant: Seeded, doc: UUID, kind: str, status: str, attempts: int = 1, last_error: str | None = None) -> None:
  await session.execute(
    text("INSERT INTO document_jobs (company_id, document_id, kind, status, attempts, last_error) VALUES (:c, :d, :k, :s, :a, :e)"),
    {"c": tenant.company_id, "d": doc, "k": kind, "s": status, "a": attempts, "e": last_error},
  )


class TestPipeline:
  async def test_is_404_for_another_companys_document(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, runner: Runner) -> None:
    other = await seed(session, name="Annat AB")
    foreign = await insert_doc(session, other)
    assert (await client.get(f"/documents/{foreign}/pipeline")).status_code == 404

  async def test_reports_the_stage_while_reading_and_never_advances_unless_asked(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, runner: Runner
  ) -> None:
    doc = await insert_doc(session, tenant, file_name="IMG_1.jpg", admission_state="admitted")
    await insert_job(session, tenant, doc, "read", "running")
    data = (await client.get(f"/documents/{doc}/pipeline")).json()["data"]
    assert (data["stage"], data["steps"]["read"], data["steps"]["classify"], data["landed"], data["title"]) == ("reading", "running", "none", None, "IMG_1")
    assert runner.calls == []

  async def test_advances_one_step_on_request_and_says_where_a_receipt_landed(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, runner: Runner
  ) -> None:
    doc = await insert_doc(session, tenant, file_name="IMG_1.jpg", admission_state="admitted", doc_type="receipt")
    await insert_job(session, tenant, doc, "read", "done")
    await insert_job(session, tenant, doc, "classify", "done")
    await insert_job(session, tenant, doc, "extract", "queued", attempts=0)
    await insert_extraction(session, tenant, doc)
    await session.execute(
      text("UPDATE document_extractions SET payload = CAST(:p AS jsonb) WHERE document_id = :d"),
      {"p": '{"merchant_name": {"value": "Balzac", "normalized": "Balzac"}}', "d": doc},
    )
    from api.tests.fixtures.pg import insert_transaction

    tx = await insert_transaction(session, tenant.company_id, tenant.user_id)
    await session.execute(
      text(
        """
          INSERT INTO invoice_inbox_items (company_id, user_id, document_id, matched_transaction_id, status, source)
          VALUES (:c, :u, :d, :t, 'received', 'upload')
        """
      ),
      {"c": tenant.company_id, "u": tenant.user_id, "d": doc, "t": tx},
    )
    data = (await client.get(f"/documents/{doc}/pipeline?advance=1")).json()["data"]
    assert runner.calls == [(str(doc), f"pipeline:{tenant.user_id}")]
    assert (data["stage"], data["title"]) == ("landing", "Kvitto Balzac")
    assert data["landed"] == {"kind": "underlag", "href": "/e/general/invoice-inbox", "label": None, "matched": True}

  async def test_says_a_receipt_landed_in_the_new_inbox_page_for_a_company_in_its_rollout_and_in_the_workspace_for_any_other(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, runner: Runner, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    doc = await insert_doc(session, tenant, admission_state="admitted", doc_type="receipt")
    await insert_job(session, tenant, doc, "read", "done")
    await insert_job(session, tenant, doc, "classify", "done")
    monkeypatch.setattr(settings, "INKORG_V2_COMPANY_IDS", str(tenant.company_id))
    landed = (await client.get(f"/documents/{doc}/pipeline")).json()["data"]["landed"]
    assert (landed["kind"], landed["href"]) == ("underlag", "/inkorg")
    monkeypatch.setattr(settings, "INKORG_V2_COMPANY_IDS", str(uuid4()))
    landed = (await client.get(f"/documents/{doc}/pipeline")).json()["data"]["landed"]
    assert (landed["kind"], landed["href"]) == ("underlag", "/e/general/invoice-inbox")

  async def test_ends_the_model_calls_of_an_advanced_step_before_the_function_is_killed(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, runner: Runner
  ) -> None:
    """One model call's own limit is twice the minute this route had in Accounted: the step's calls end 45 s after the
    handler starts."""
    doc = await insert_doc(session, tenant, admission_state="admitted")
    await insert_job(session, tenant, doc, "read", "failed", last_error="reader_unavailable: Request timed out: the run's time was up 44 s into the model call")
    before = time.time() * 1000
    res = await client.get(f"/documents/{doc}/pipeline?advance=1")
    after = time.time() * 1000
    assert res.status_code == 200
    # A step cut by the clock with attempts left is still on its way: the worker has it.
    data = res.json()["data"]
    assert (data["stage"], data["steps"]["read"]) == ("reading", "queued")
    [stop] = runner.model_stops
    assert stop is not None and before + 45_000 <= stop <= after + 45_000

  async def test_outside_the_brain_an_untyped_document_and_an_agreement_land_on_the_document_page(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, runner: Runner, arkiv_fake: ArkivFake
  ) -> None:
    arkiv_fake.brain = False
    for doc_type, kind in (("other", "review"), ("agreement.loan", "document")):
      doc = await insert_doc(session, tenant, file_name="IMG_1.jpg", admission_state="admitted", doc_type=doc_type)
      await insert_job(session, tenant, doc, "read", "done")
      await insert_job(session, tenant, doc, "classify", "done")
      data = (await client.get(f"/documents/{doc}/pipeline")).json()["data"]
      assert data["stage"] == "landed"
      assert (data["landed"]["kind"], data["landed"]["href"]) == (kind, f"/arkiv/dokument/{doc}")

  async def test_in_the_brain_says_an_agreement_landed_on_its_own_page_and_a_document_nobody_could_read_failed(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, runner: Runner, arkiv_fake: ArkivFake
  ) -> None:
    arkiv_fake.brain = True
    doc = await insert_doc(session, tenant, file_name="IMG_1.jpg", admission_state="admitted", doc_type="agreement.loan")
    for kind in ("read", "classify", "extract", "derive"):
      await insert_job(session, tenant, doc, kind, "done")
    agreement = (
      await session.execute(
        text("INSERT INTO agreements (company_id, source_document_id, kind, title) VALUES (:c, :d, 'loan', 'Lån 500050956') RETURNING id"),
        {"c": tenant.company_id, "d": doc},
      )
    ).scalar_one()
    data = (await client.get(f"/documents/{doc}/pipeline")).json()["data"]
    assert (data["stage"], data["title"]) == ("landed", "Lån 500050956")
    assert data["landed"] == {"kind": "agreement", "href": f"/arkiv/avtal/{agreement}", "label": "Lån 500050956", "matched": False}

    unread = await insert_doc(session, tenant, file_name="IMG_2.jpg", admission_state="admitted")
    await insert_job(session, tenant, unread, "read", "failed", attempts=5, last_error="download_failed: Object not found")
    data = (await client.get(f"/documents/{unread}/pipeline")).json()["data"]
    assert (data["stage"], data["steps"]["read"], data["error"]) == ("failed", "failed", "download_failed: Object not found")


class Reader:
  def __init__(self) -> None:
    self.calls: list[tuple[Any, str]] = []
    self.error: Exception | None = None

  async def __call__(self, session: Any, company_id: Any, document_id: str) -> dict[str, Any]:
    self.calls.append((company_id, document_id))
    if self.error is not None:
      raise self.error
    return {"status": "skipped", "reason": "already_read"}


@pytest.fixture
def reader(monkeypatch: pytest.MonkeyPatch) -> Reader:
  fake = Reader()
  monkeypatch.setattr(documents_service, "ensure_document_read", fake)
  return fake


class TestText:
  async def test_is_404_for_a_document_that_is_not_the_companys(self, client: httpx.AsyncClient, tenant: Seeded, reader: Reader) -> None:
    assert (await client.get(f"/documents/{uuid4()}/text")).status_code == 404
    assert reader.calls == []

  async def test_is_404_for_an_id_that_is_not_a_uuid_before_any_query(self, client: httpx.AsyncClient, tenant: Seeded, reader: Reader) -> None:
    # Postgres refused `new` in the document filter, and the route answered 500.
    res = await client.get("/documents/new/text")
    assert (res.status_code, res.json()["error"]["code"]) == (404, "DOC_NOT_FOUND")
    assert reader.calls == []

  async def test_reads_on_demand_what_the_lanes_left_then_returns_the_pages(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, reader: Reader
  ) -> None:
    doc = await insert_doc(session, tenant, page_count=2)
    await insert_page(session, tenant, doc, 1, "Sida ett", reader="pdf_text")
    await insert_page(session, tenant, doc, 2, "Sida två", reader="claude_vision")
    res = await client.get(f"/documents/{doc}/text")
    assert (res.status_code, res.json()) == (
      200,
      {
        "data": {
          "document_id": str(doc),
          "page_count": 2,
          "pages": [{"page_no": 1, "text": "Sida ett", "reader": "pdf_text"}, {"page_no": 2, "text": "Sida två", "reader": "claude_vision"}],
          "truncated": False,
        }
      },
    )
    assert reader.calls == [(tenant.company_id, str(doc))]

  async def test_still_answers_with_what_is_stored_when_the_on_demand_read_fails(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, reader: Reader
  ) -> None:
    reader.error = RuntimeError("storage down")
    doc = await insert_doc(session, tenant, page_count=1)
    await insert_page(session, tenant, doc, 1, "Sida ett")
    res = await client.get(f"/documents/{doc}/text")
    assert res.status_code == 200
    assert len(res.json()["data"]["pages"]) == 1
