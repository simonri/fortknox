"""The question list in the app (agent.api.15): port of src/app/api/questions/__tests__/routes.test.ts over real rows, with the evidence lines,
the linked operations and Hem's reads behind it."""

from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.agent.questions import events, evidence_lines, lists, person_answers
from api.agent.questions.person_answers import count_open_questions, has_answer_since
from api.common.dates import today_iso_stockholm
from api.reconciliation import db
from api.settings import settings
from api.tests.agent.conftest import Calls, insert_row, pending_operation, scalars, second_company, set_role
from api.tests.fixtures.pg import Line, Seeded, insert_document, insert_posted_journal_entry, insert_transaction, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

QUESTION = "Varför är betalningen till Leverantören AB 4 990 kr i november, mot 997 kr i oktober?"
OPTIONS = [{"id": "more", "label": "Fler licenser"}, {"id": "annual", "label": "Årsbetalning"}]
NOTE = "Betalningen på 4 990 kr är bokförd mot leverantörens faktura."
MISSING = "e0000000-0000-4000-8000-0000000000ff"


@pytest.fixture(autouse=True)
def _switched_on(tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "COMPANY_QUESTIONS_COMPANY_IDS", str(tenant.company_id))


def switch_off(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "COMPANY_QUESTIONS_COMPANY_IDS", "")


def ago(**delta: float) -> datetime:
  return datetime.now(UTC) - timedelta(**delta)


async def file(session: AsyncSession, tenant: Seeded, **over: Any) -> str:
  values = {"company_id": tenant.company_id, "question": QUESTION, "options": OPTIONS, "fingerprint": uuid4().hex * 2, "created_at": ago(days=1)}
  return await insert_row(session, "company_questions", **{**values, **over})


async def answered(session: AsyncSession, tenant: Seeded, **over: Any) -> str:
  ending = {"status": "answered", "answer_option": "more", "answered_by": tenant.user_id, "answered_at": ago(minutes=2), "answered_via": "app"}
  return await file(session, tenant, **{**ending, **over})


async def settled(session: AsyncSession, tenant: Seeded, **over: Any) -> str:
  ending = {"status": "closed", "close_reason": "settled", "answered_at": ago(hours=2), "answered_via": "claude"}
  return await file(session, tenant, **{**ending, **over})


@pytest_asyncio.fixture
async def transaction(session: AsyncSession, tenant: Seeded) -> str:
  row = await insert_transaction(session, tenant.company_id, tenant.user_id)
  await session.execute(
    text("UPDATE transactions SET date = '2026-11-03', description = 'KORTKOP', merchant_name = 'Leverantören AB', amount = -4990 WHERE id = :id"), {"id": row}
  )
  return str(row)


async def stored(session: AsyncSession, question_id: str) -> dict[str, Any]:
  row = await db.one(session, "SELECT * FROM company_questions WHERE id = CAST(:id AS uuid)", {"id": question_id})
  assert row is not None
  return row


async def facts(session: AsyncSession, tenant: Seeded) -> list[dict[str, Any]]:
  sql = "SELECT id, content, source, source_ref, is_active, created_by_user_id FROM agent_memory WHERE company_id = :c"
  return await db.rows(session, sql, {"c": tenant.company_id})


async def question_events(session: AsyncSession, tenant: Seeded) -> list[tuple[str, Any]]:
  sql = "SELECT event_type, data FROM event_log WHERE company_id = :c AND event_type LIKE 'company_question.%'"
  return [(row["event_type"], row["data"]) for row in await db.rows(session, sql, {"c": tenant.company_id})]


def code(response: httpx.Response) -> str:
  return response.json()["error"]["code"]


async def questions(client: httpx.AsyncClient) -> list[dict[str, Any]]:
  response = await client.get("/questions")
  assert response.status_code == 200
  return response.json()["data"]


class TestList:
  async def test_401_when_not_authenticated(self, anonymous: httpx.AsyncClient) -> None:
    assert (await anonymous.get("/questions")).status_code == 401

  async def test_409_where_the_list_is_not_switched_on(self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    switch_off(monkeypatch)
    response = await client.get("/questions")
    assert (response.status_code, code(response)) == (409, "COMPANY_QUESTIONS_OFF")

  async def test_the_open_questions_the_oldest_first_with_their_evidence_lines_for_a_read_only_member_too(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, transaction: str
  ) -> None:
    await set_role(session, tenant, "viewer")
    newer = await file(session, tenant, created_at=ago(hours=1))
    older = await file(session, tenant, why="För kontots skull.", evidence=[{"kind": "transaction", "id": transaction}])
    await file(session, tenant, company_id=await second_company(session, tenant))
    first, second = await questions(client)
    assert (second["question_id"], second["evidence"]) == (newer, [])
    assert {**first, "asked_at": None} == {
      "question_id": older,
      "question": QUESTION,
      "why": "För kontots skull.",
      "options": OPTIONS,
      "evidence": [
        {
          "kind": "transaction",
          "id": transaction,
          "found": True,
          "date": "2026-11-03",
          "label": "Leverantören AB",
          "detail": None,
          "amount": -4990,
          "currency": "SEK",
          "href": f"/transactions?highlight={transaction}",
        }
      ],
      "asked_at": None,
    }

  async def test_a_line_for_every_kind_of_record_and_one_not_found(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    lines = (Line("5010", debit_amount=800), Line("2641", debit_amount=200), Line("1930", credit_amount=1000))
    entry = await insert_posted_journal_entry(session, tenant, voucher_number=7, lines=lines)
    await insert_row(
      session,
      "chart_of_accounts",
      user_id=tenant.user_id,
      company_id=tenant.company_id,
      account_number="1930",
      account_name="Företagskonto",
      account_class=1,
      account_type="asset",
      normal_balance="debit",
    )
    customer = await insert_row(session, "customers", company_id=tenant.company_id, user_id=tenant.user_id, name="Kund AB", customer_type="swedish_business")
    supplier = await insert_row(session, "suppliers", company_id=tenant.company_id, user_id=tenant.user_id, name="Lev AB", supplier_type="swedish_business")
    owner = {"company_id": tenant.company_id, "user_id": tenant.user_id}
    dates = {"invoice_date": date(2026, 5, 2), "due_date": date(2026, 6, 1)}
    invoice = await insert_row(session, "invoices", **owner, **dates, customer_id=UUID(customer), invoice_number="F-9", total=1250, currency="EUR")
    bill = await insert_row(
      session,
      "supplier_invoices",
      **{**owner, **dates, "supplier_id": UUID(supplier), "supplier_invoice_number": "L-3", "total": 99.5, "currency": "SEK", "arrival_number": 1},
    )
    document = await insert_document(session, tenant, None)
    long_fact = "Hyran gäller lagret. " * 20
    fact = await insert_row(session, "agent_memory", company_id=tenant.company_id, kind="fact", content=long_fact, source="user_taught")
    refs = [
      ("journal_entry", str(entry)),
      ("invoice", invoice),
      ("supplier_invoice", bill),
      ("document", str(document)),
      ("fact", fact),
      ("account", "1930"),
      ("account", "nope"),
      ("transaction", MISSING),
    ]
    await file(session, tenant, evidence=[{"kind": kind, "id": id_} for kind, id_ in refs])
    [question] = await questions(client)
    shown = [(line["kind"], line["found"], line["label"], line["detail"], line["amount"], line["currency"], line["href"]) for line in question["evidence"]]
    description = (await scalars(session, "SELECT description FROM journal_entries WHERE id = :id", id=entry))[0]
    assert shown == [
      ("journal_entry", True, "A7", description, 1000, "SEK", f"/bookkeeping/{entry}"),
      ("invoice", True, "Kund AB", "F-9", 1250, "EUR", f"/invoices/{invoice}"),
      ("supplier_invoice", True, "Lev AB", "L-3", 99.5, "SEK", f"/supplier-invoices/{bill}"),
      ("document", True, "A31_underlag.pdf", None, None, None, f"/api/documents/{document}/inline"),
      ("fact", True, f"{long_fact[:239].rstrip()}…", None, None, None, None),
      ("account", True, "1930", "Företagskonto", -1000, "SEK", None),
      ("account", False, None, None, None, None, None),
      ("transaction", False, None, None, None, None, None),
    ]
    assert question["evidence"][1]["date"] == "2026-05-02"
    assert question["evidence"][5]["date"] == today_iso_stockholm()

  async def test_then_the_answered_questions_with_the_answer_as_given_and_the_operations_linked_to_them(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, transaction: str
  ) -> None:
    await answered(session, tenant, answered_at=ago(days=91))
    written = await answered(session, tenant, answer_option=None, answer_text="En ny licens.", answered_at=ago(hours=3))
    chosen = await answered(session, tenant)
    entry_id = str(uuid4())
    committed = await pending_operation(
      session,
      tenant,
      None,
      title="Bokför",
      status="committed",
      params={"transaction_id": transaction},
      result_data={"journal_entry_id": entry_id},
      preview_data={"document_file_name": "kvitto.pdf", "voucher_label": " A12 "},
    )
    waiting = await pending_operation(session, tenant, None, title="Vänta", operation_type="create_invoice", result_data={"journal_entry_id": entry_id})
    for days, operation_id in ((1, waiting), (2, committed)):
      link = {"company_id": tenant.company_id, "question_id": UUID(chosen), "operation_id": UUID(operation_id), "created_at": ago(days=days)}
      await session.execute(
        text("""
          INSERT INTO company_question_operations (company_id, question_id, operation_id, created_at)
          VALUES (:company_id, :question_id, :operation_id, :created_at)
        """),
        link,
      )
    listed = await questions(client)
    assert [(question["question_id"], question["answered"]["answer"]) for question in listed] == [(chosen, "Fler licenser"), (written, "En ny licens.")]
    assert listed[1]["operations"] == []
    first, second = ({**operation, "operation_number": None} for operation in listed[0]["operations"])
    assert first == {
      "operation_id": committed,
      "operation_number": None,
      "operation_type": "categorize_transaction",
      "title": "Bokför",
      "status": "committed",
      "journal_entry_id": entry_id,
      "bank_row": {"label": "Leverantören AB", "amount": -4990, "currency": "SEK"},
      "document_name": "kvitto.pdf",
      "voucher_label": "A12",
    }
    # Only a committed operation has posted something.
    assert (second["operation_id"], second["journal_entry_id"], second["bank_row"]) == (waiting, None, None)

  async def test_then_the_settled_questions_with_the_note_and_the_records_of_their_close(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, transaction: str
  ) -> None:
    closed = await settled(session, tenant, close_note=NOTE, close_evidence=[{"kind": "transaction", "id": transaction}])
    await settled(session, tenant, close_reason="withdrawn")
    unanswered = await file(session, tenant)
    first, last = await questions(client)
    assert (first["question_id"], "settled" in first, "operations" in first) == (unanswered, False, False)
    assert (last["question_id"], last["question"], last["evidence"], last["operations"]) == (closed, QUESTION, [], [])
    assert last["settled"]["close_note"] == NOTE
    assert last["settled"]["closed_at"] == (await stored(session, closed))["answered_at"]
    [line] = last["settled"]["close_evidence"]
    assert (line["found"], line["label"], line["amount"]) == (True, "Leverantören AB", -4990)

  async def test_a_question_settled_without_a_note_and_without_records_has_neither(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded
  ) -> None:
    await settled(session, tenant)
    [question] = await questions(client)
    assert (question["settled"]["close_note"], question["settled"]["close_evidence"]) == (None, [])

  async def test_operations_that_cannot_be_read_leave_the_questions(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await answered(session, tenant)
    monkeypatch.setattr(person_answers, "question_operations", Calls(RuntimeError("boom")))
    [question] = await questions(client)
    assert question["operations"] == []


@pytest.mark.parametrize("action", ["answer", "close", "reopen"])
class TestWritingDoors:
  """What the answer, the close and the undo refuse alike."""

  BODY = {"answer": {"option_id": "more"}, "close": {"reason": "dont_know"}, "reopen": None}

  async def post(self, client: httpx.AsyncClient, action: str, question_id: str) -> httpx.Response:
    return await client.post(f"/questions/{question_id}/{action}", json=self.BODY[action])

  async def test_401_when_not_authenticated(self, anonymous: httpx.AsyncClient, action: str) -> None:
    assert (await self.post(anonymous, action, MISSING)).status_code == 401

  async def test_403_for_a_read_only_member(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, action: str) -> None:
    question_id = await file(session, tenant)
    await set_role(session, tenant, "viewer")
    assert (await self.post(client, action, question_id)).status_code == 403
    assert (await stored(session, question_id))["status"] == "open"

  async def test_404_for_a_question_that_is_not_the_companys_and_for_an_id_that_is_no_uuid(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, action: str
  ) -> None:
    others = await file(session, tenant, company_id=await second_company(session, tenant))
    for question_id in (others, MISSING, "nope"):
      response = await self.post(client, action, question_id)
      assert (response.status_code, code(response)) == (404, "COMPANY_QUESTION_NOT_FOUND")
    assert await facts(session, tenant) == []

  async def test_409_where_the_list_is_not_switched_on(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch, action: str
  ) -> None:
    question_id = await file(session, tenant)
    switch_off(monkeypatch)
    response = await self.post(client, action, question_id)
    assert (response.status_code, code(response)) == (409, "COMPANY_QUESTIONS_OFF")


class TestAnswer:
  async def test_400_for_both_an_option_and_a_text_neither_an_unknown_field_and_an_option_it_does_not_have(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded
  ) -> None:
    question_id = await file(session, tenant)
    for body in ({"option_id": "more", "text": "Ja"}, {}, {"text": "  "}, {"text": "x" * 1001}, {"text": "Ja", "extra": 1}, {"option_id": "other"}):
      assert (await client.post(f"/questions/{question_id}/answer", json=body)).status_code == 400, body
    assert await facts(session, tenant) == []

  async def test_saves_the_fact_in_the_readers_language_and_answers_the_sentence_that_was_saved(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded
  ) -> None:
    question_id = await file(session, tenant)
    response = await client.post(f"/questions/{question_id}/answer", json={"option_id": " more "}, headers={"cookie": "gnubok-locale=en"})
    sentence = f"{QUESTION} Answer: Fler licenser"
    [fact] = await facts(session, tenant)
    assert (response.status_code, response.json()) == (200, {"data": {"question_id": question_id, "fact_id": fact["id"], "fact": sentence}})
    assert {**fact, "id": None} == {
      "id": None,
      "content": sentence,
      "source": "user_taught",
      "source_ref": f"question:{question_id}",
      "is_active": True,
      "created_by_user_id": str(tenant.user_id),
    }
    row = await stored(session, question_id)
    ending = {"status": "answered", "answer_option": "more", "answer_text": None, "fact_id": fact["id"], "answered_by": str(tenant.user_id)}
    assert {key: row[key] for key in (*ending, "answered_via")} == {**ending, "answered_via": "app"}
    [(event_type, data)] = await question_events(session, tenant)
    assert event_type == "company_question.answered"
    # Ids and state only: never the question or the answer.
    assert QUESTION not in str(data)

  async def test_an_answer_in_the_persons_own_words(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    question_id = await file(session, tenant)
    response = await client.post(f"/questions/{question_id}/answer", json={"text": " En ny licens. "})
    assert response.json()["data"]["fact"] == f"{QUESTION} Svar: En ny licens."
    assert (await stored(session, question_id))["answer_text"] == "En ny licens."

  async def test_409_for_a_question_that_has_already_ended(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    question_id = await answered(session, tenant)
    response = await client.post(f"/questions/{question_id}/answer", json={"text": "Ja"})
    assert (response.status_code, code(response)) == (409, "COMPANY_QUESTION_ALREADY_ENDED")
    assert await facts(session, tenant) == []

  async def test_the_fact_is_taken_back_when_the_question_ends_in_between(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    question_id = await file(session, tenant)
    real = person_answers.answer_question

    async def too_late(session: AsyncSession, **kwargs: Any) -> Any:
      await session.execute(text("UPDATE company_questions SET status = 'closed', close_reason = 'withdrawn', answered_at = now()"))
      return await real(session, **kwargs)

    monkeypatch.setattr(person_answers, "answer_question", too_late)
    response = await client.post(f"/questions/{question_id}/answer", json={"text": "Ja"})
    assert (response.status_code, code(response)) == (409, "COMPANY_QUESTION_ALREADY_ENDED")
    assert await facts(session, tenant) == []

  async def test_an_answer_stands_when_its_event_is_not_delivered(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    question_id = await file(session, tenant)
    monkeypatch.setattr(events.event_bus, "emit", Calls(RuntimeError("bus down")))
    assert (await client.post(f"/questions/{question_id}/answer", json={"text": "Ja"})).status_code == 200
    assert (await stored(session, question_id))["status"] == "answered"


class TestClose:
  async def test_400_for_a_reason_the_app_does_not_close_with_a_note_or_records(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    question_id = await file(session, tenant)
    records = [{"kind": "transaction", "id": MISSING}]
    for body in ({"reason": "settled"}, {"reason": "withdrawn"}, {}, {"reason": "dont_know", "note": NOTE}, {"reason": "not_relevant", "evidence": records}):
      assert (await client.post(f"/questions/{question_id}/close", json=body)).status_code == 400, body
    assert (await stored(session, question_id))["status"] == "open"

  @pytest.mark.parametrize("reason", ["dont_know", "not_relevant"])
  async def test_closes_the_question_with_the_reason_and_saves_no_fact(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, reason: str
  ) -> None:
    question_id = await file(session, tenant)
    response = await client.post(f"/questions/{question_id}/close", json={"reason": reason})
    assert (response.status_code, response.json()) == (200, {"data": {"question_id": question_id, "close_reason": reason}})
    row = await stored(session, question_id)
    assert (row["status"], row["answered_by"], row["answered_via"], row["close_note"], row["close_evidence"]) == (
      "closed",
      str(tenant.user_id),
      "app",
      None,
      [],
    )
    assert await facts(session, tenant) == []
    assert [event_type for event_type, _ in await question_events(session, tenant)] == ["company_question.closed"]


class TestReopen:
  async def test_opens_the_question_again_and_retires_the_fact_the_answer_saved(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    question_id = await file(session, tenant)
    await client.post(f"/questions/{question_id}/answer", json={"option_id": "more"})
    response = await client.post(f"/questions/{question_id}/reopen")
    assert (response.status_code, response.json()) == (200, {"data": {"question_id": question_id}})
    row = await stored(session, question_id)
    emptied = ("close_reason", "answer_option", "answer_text", "fact_id", "answered_by", "answered_at", "answered_via")
    assert (row["status"], {row[key] for key in emptied}) == ("open", {None})
    assert [fact["is_active"] for fact in await facts(session, tenant)] == [False]
    assert [event_type for event_type, _ in await question_events(session, tenant)] == ["company_question.answered", "company_question.reopened"]
    # Open again: there is nothing left to undo.
    assert (await client.post(f"/questions/{question_id}/reopen")).status_code == 409

  async def test_a_note_and_records_the_close_carried_go_and_a_fact_saved_elsewhere_stays(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded
  ) -> None:
    close = {"close_note": NOTE, "close_evidence": [{"kind": "account", "id": "1930"}], "answered_by": tenant.user_id, "answered_via": "app"}
    closed = await settled(session, tenant, **close, answered_at=ago(minutes=9))
    fact = await insert_row(session, "agent_memory", company_id=tenant.company_id, kind="fact", content="Svaret", source="user_taught", source_ref="mcp")
    linked = await answered(session, tenant, fact_id=UUID(fact))
    for question_id in (closed, linked):
      assert (await client.post(f"/questions/{question_id}/reopen")).status_code == 200
    row = await stored(session, closed)
    assert (row["status"], row["close_note"], row["close_evidence"]) == ("open", None, [])
    assert [kept["is_active"] for kept in await facts(session, tenant)] == [True]

  async def test_409_with_a_swedish_sentence_for_an_answer_that_can_no_longer_be_undone(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded
  ) -> None:
    for question_id in (
      await file(session, tenant),
      await answered(session, tenant, answered_at=ago(minutes=11)),
      await answered(session, tenant, answered_by=await insert_user(session)),
      await answered(session, tenant, answered_via="whatsapp"),
    ):
      response = await client.post(f"/questions/{question_id}/reopen")
      assert (response.status_code, code(response)) == (409, "COMPANY_QUESTION_UNDO_REFUSED")
      assert "ångra" in response.json()["error"]["message"].lower()


class TestHemAndTheBriefing:
  async def test_the_open_questions_and_a_recent_answer_are_counted(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    for _ in range(6):
      await file(session, tenant)
    await answered(session, tenant, answered_at=ago(minutes=5))
    assert await count_open_questions(session, tenant.company_id) == 5
    assert await has_answer_since(session, tenant.company_id, ago(minutes=6))
    assert not await has_answer_since(session, tenant.company_id, ago(minutes=4))
    assert len(await lists.list_open_questions_for_briefing(session, tenant.company_id)) == 5
    switch_off(monkeypatch)
    assert (await count_open_questions(session, tenant.company_id), await lists.list_open_questions_for_briefing(session, tenant.company_id)) == (0, [])
    assert not await has_answer_since(session, tenant.company_id, ago(minutes=6))

  async def test_a_failed_read_is_none_and_leaves_the_transaction_usable(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    await file(session, tenant)

    async def broken(session: AsyncSession, *_: Any) -> None:
      await session.execute(text("SELECT 1 / 0"))

    for name in ("one", "rows"):
      monkeypatch.setattr(db, name, broken)
    assert await count_open_questions(session, tenant.company_id) == 0
    assert not await has_answer_since(session, tenant.company_id, ago(days=1))
    assert await lists.list_open_questions_for_briefing(session, tenant.company_id) == []
    assert await scalars(session, "SELECT 1") == [1]

  async def test_no_evidence_asks_nothing(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    reads = Calls([])
    monkeypatch.setattr(db, "rows", reads)
    assert await evidence_lines.evidence_lines(session, tenant.company_id, [[], []]) == [[], []]
    assert reads.seen == []
