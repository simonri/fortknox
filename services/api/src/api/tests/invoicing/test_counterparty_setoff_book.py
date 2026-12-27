"""Port of src/lib/invoices/counterparty-setoff/__tests__/book.test.ts (12 cases): the dry run's preview, the refusals answered before the
database is asked, the booking through the posting port, its refusals and races translated, and the best-effort rest after it (the
archived note, the paid events, the reserve release).

Against real rows, with the documents bucket in memory; the RPC's own rules are tests/parties/test_counterparty_setoff_pg.py's. The
cases about an answer the rows would not give (a race, a failure, öre the plan did not know of) stand in for the engine door."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from api.bookkeeping import document_service
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.service import BookkeepingDatabaseError
from api.common.db import DBContext, set_session_context
from api.invoices import counterparty_setoff, counterparty_setoff_note
from api.invoices.counterparty_setoff import BookSetoffInput, book_counterparty_setoff, setoff_id
from api.models.user import User
from api.settings import settings
from api.tests.bookkeeping.documents_fakes import FakeBucket, bucket_fixture  # noqa: F401 (fixture)
from api.tests.bookkeeping.engine_api05 import Emitted, pg_failure, record_events
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from api.tests.parties.test_counterparty_setoff_pg import (
  Pair,
  d,
  insert_pair,
  invoice_state,
  lines,
  rounded_pair,
  rows,
  run,
  setoff_voucher_count,
  supplier_invoice_state,
  voucher_lines,
)
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TODAY = "2026-10-21"


@dataclass
class World:
  session: AsyncSession
  s: Seeded
  pair: Pair
  emitted: Emitted
  released: list[dict[str, Any]]
  notes: list[counterparty_setoff_note.SetoffNoteInput]

  async def book(self, *, dry_run: bool = False, pair: Pair | None = None, **over: Any) -> OperationOutcome:
    pair = pair or self.pair
    setoff = BookSetoffInput(**{"invoice_id": str(pair.invoice_id), "supplier_invoice_id": str(pair.supplier_invoice_id), **over})
    ctx = OperationContext(self.session, self.s.company_id, self.s.user_id, structlog.get_logger())
    return await book_counterparty_setoff(ctx, setoff, dry_run=dry_run)

  async def vouchers(self) -> int:
    return await setoff_voucher_count(self.session, self.s.company_id)


@pytest_asyncio.fixture
async def world(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, bucket: FakeBucket) -> World:
  s = await seed_company(session)
  pair = await insert_pair(session, s)
  await set_session_context(session, DBContext(user_id=s.user_id, company_id=s.company_id, actor_type="user"))
  made = World(session, s, pair, record_events(monkeypatch), [], [])

  async def release(_session: AsyncSession, company_id: Any, user_id: Any, params: dict[str, Any]) -> None:
    made.released.append({"company": company_id, "user": user_id, **params})

  render = counterparty_setoff_note.render_setoff_note

  async def rendered(note: counterparty_setoff_note.SetoffNoteInput) -> bytes:
    made.notes.append(note)
    return await render(note)

  monkeypatch.setattr(counterparty_setoff, "release_doubtful_reserve_after_change", release)
  monkeypatch.setattr(counterparty_setoff_note, "render_setoff_note", rendered)
  monkeypatch.setattr(counterparty_setoff, "today_iso_stockholm", lambda: TODAY)
  return made


type Door = Callable[..., Awaitable[Any]]


@pytest.fixture
def door(monkeypatch: pytest.MonkeyPatch) -> Callable[[Any], list[dict[str, Any]]]:
  """The posting port's SQL step, answering (or raising) what the test gives; the arguments it was called with."""

  def install(answer: Any) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def commit(_session: AsyncSession, _company_id: Any, _user_id: Any, *, fn: str, args: list[dict[str, Any]]) -> Any:
      assert fn == "book_counterparty_setoff"
      calls.extend(args)
      if isinstance(answer, Exception):
        raise answer
      return answer

    monkeypatch.setattr(counterparty_setoff.posting_port, "commit_sql_posting", commit)
    return calls

  return install


def answer_of(world: World, journal_entry_id: str, **over: Any) -> dict[str, Any]:
  """What the booking answers once it has settled the customer invoice of the pair."""
  return {
    "ok": True,
    "setoff_id": str(uuid4()),
    "journal_entry_id": journal_entry_id,
    "voucher_series": "A",
    "voucher_number": 42,
    "party_id": str(world.pair.party_id),
    "amount": d(1000),
    "ore_rounding": d(0),
    "receivable_account": "1510",
    "payable_account": "2440",
    "invoice": {"invoice_id": str(world.pair.invoice_id), "status": "paid", "remaining_amount": d(0)},
    "supplier_invoice": {"supplier_invoice_id": str(world.pair.supplier_invoice_id), "status": "partially_paid", "remaining_amount": d(3504)},
    **over,
  }


class TestDryRun:
  async def test_answers_the_preview_and_writes_nothing(self, world: World) -> None:
    outcome = await world.book(dry_run=True, setoff_date="2026-09-30", note=" Flexavtal ")
    assert (outcome.ok, outcome.dry_run) == (True, True)
    preview = outcome.preview
    assert {key: preview[key] for key in ("party_id", "customer_name", "supplier_name", "amount", "setoff_date", "note", "net", "lines")} == {
      "party_id": str(world.pair.party_id),
      "customer_name": "Exempel Energi AB (Anläggning Norr)",
      "supplier_name": "Exempel Energi AB (Anläggning)",
      "amount": 1388,
      "setoff_date": "2026-09-30",
      "note": "Flexavtal",
      "net": {"direction": "we_pay", "amount": 3116},
      "lines": [
        {"account_number": "2440", "debit_amount": 1388, "credit_amount": 0},
        {"account_number": "1510", "debit_amount": 0, "credit_amount": 1388},
      ],
    }
    assert preview["invoice"] == {
      "invoice_id": str(world.pair.invoice_id),
      "number": f"F-{str(world.pair.invoice_id)[:8]}",
      "remaining_before": 1388,
      "remaining_after": 0,
      "status_after": "paid",
      "ore_rounding": 0,
    }
    supplier = preview["supplier_invoice"]
    assert (supplier["remaining_before"], supplier["remaining_after"], supplier["status_after"]) == (4504, 3116, "partially_paid")
    assert await world.vouchers() == 0
    assert world.emitted.events == []

  async def test_previews_the_3740_line_when_the_setoff_absorbs_oresavrundning(self, world: World) -> None:
    await run(world.session, "UPDATE invoices SET total = 3136.18, remaining_amount = 3136.18 WHERE id = :id", id=world.pair.invoice_id)
    outcome = await world.book(dry_run=True, amount=d(3136), setoff_date="2026-09-30")
    assert outcome.preview["amount"] == 3136
    assert {key: outcome.preview["invoice"][key] for key in ("remaining_after", "status_after", "ore_rounding")} == {
      "remaining_after": 0,
      "status_after": "paid",
      "ore_rounding": 0.18,
    }
    assert outcome.preview["net"] == {"direction": "we_pay", "amount": 1368}
    assert outcome.preview["lines"] == [
      {"account_number": "2440", "debit_amount": 3136, "credit_amount": 0},
      {"account_number": "1510", "debit_amount": 0, "credit_amount": 3136.18},
      {"account_number": "3740", "debit_amount": 0.18, "credit_amount": 0},
    ]

  async def test_refuses_before_the_database(self, world: World, door: Any) -> None:
    calls = door(AssertionError("the booking was asked"))
    signed_in = DBContext(user_id=world.s.user_id, company_id=world.s.company_id, actor_type="user")
    await set_session_context(world.session, DBContext())
    theirs = await insert_pair(world.session, await seed_company(world.session))
    await set_session_context(world.session, signed_in)
    refusals = [
      ({"pair": theirs}, "SETOFF_INVOICE_NOT_FOUND"),
      ({"invoice_id": str(uuid4())}, "SETOFF_INVOICE_NOT_FOUND"),
      ({"supplier_invoice_id": str(uuid4())}, "SETOFF_SUPPLIER_INVOICE_NOT_FOUND"),
      ({"amount": d(5000)}, "SETOFF_AMOUNT_EXCEEDS_REMAINING"),
      ({"expected_party_id": "someone-else"}, "SETOFF_PARTY_MISMATCH"),
    ]
    for over, code in refusals:
      outcome = await world.book(**over)
      assert (outcome.ok, outcome.code) == (False, code)
    exceeds = await world.book(amount=d(5000))
    assert exceeds.details == {"amount": 5000, "invoice_remaining": 1388, "supplier_invoice_remaining": 4504}

    c = world.s.company_id
    await run(
      world.session,
      "INSERT INTO company_settings (user_id, company_id, bookkeeping_locked_through) VALUES (:u, :c, '2026-10-21')",
      u=world.s.user_id,
      c=c,
    )
    locked = await world.book()
    assert (locked.code, locked.details) == ("SETOFF_PERIOD_LOCKED", {"setoff_date": TODAY, "reason": "company_lock_date_covers"})
    await run(world.session, "UPDATE company_settings SET bookkeeping_locked_through = NULL WHERE company_id = :c", c=c)
    await run(world.session, "UPDATE fiscal_periods SET period_end = '2026-09-30' WHERE company_id = :c", c=c)
    for dry_run in (True, False):
      assert (await world.book(dry_run=dry_run)).code == "SETOFF_NO_FISCAL_PERIOD"
    assert calls == []


class TestBooking:
  async def test_books_through_the_posting_port_and_answers_the_result(self, world: World, bucket: FakeBucket) -> None:
    session, pair, c = world.session, world.pair, world.s.company_id
    for column, id_ in (("potential_invoice_id", pair.invoice_id), ("potential_supplier_invoice_id", pair.supplier_invoice_id)):
      await run(
        session,
        f"INSERT INTO transactions (user_id, company_id, date, description, amount, currency, {column}) VALUES (:u, :c, '2026-09-30', 'x', 1, 'SEK', :i)",
        u=world.s.user_id,
        c=c,
        i=id_,
      )
    outcome = await world.book(setoff_date="2026-09-30", note="Flexavtal")
    assert (outcome.ok, outcome.dry_run, outcome.warnings) == (True, False, []), outcome
    entry_id, document_id = outcome.data["journal_entry_id"], outcome.data["underlag_document_id"]
    [(number,)] = await rows(session, "SELECT voucher_number FROM journal_entries WHERE source_type = 'counterparty_setoff' AND company_id = :c", c=c)
    assert outcome.data == {
      "setoff_id": setoff_id(str(pair.invoice_id), str(pair.supplier_invoice_id), 0),
      "journal_entry_id": entry_id,
      "voucher_series": "A",
      "voucher_number": number,
      "party_id": str(pair.party_id),
      "amount": 1388,
      "setoff_date": "2026-09-30",
      "invoice": {"invoice_id": str(pair.invoice_id), "status": "paid", "remaining_amount": 0},
      "supplier_invoice": {"supplier_invoice_id": str(pair.supplier_invoice_id), "status": "partially_paid", "remaining_amount": 3116},
      "net": {"direction": "we_pay", "amount": 3116},
      "underlag_document_id": document_id,
    }
    assert await voucher_lines(session, entry_id) == lines(("2440", 1388, 0), ("1510", 0, 1388))
    assert await invoice_state(session, pair.invoice_id) == ("paid", d(1388), d(0))
    assert (await supplier_invoice_state(session, pair.supplier_invoice_id))[:3] == ("partially_paid", d(1388), d(3116))
    assert await rows(session, "SELECT id::text, note FROM counterparty_setoffs WHERE company_id = :c", c=c) == [(outcome.data["setoff_id"], "Flexavtal")]

    # The note goes on the set-off's own verifikat.
    name = f"Kvittningsavrakning_2026-09-30_F_{str(pair.invoice_id)[:8]}.pdf"
    assert await rows(
      session, "SELECT file_name, mime_type, upload_source, journal_entry_id::text, link_basis FROM document_attachments WHERE id::text = :id", id=document_id
    ) == [(name, "application/pdf", "system", entry_id, "system_derived")]
    assert [data[:5] for _, data, _, _ in bucket.calls["upload"]] == [b"%PDF-"]
    [note] = world.notes
    assert (note.voucher_label, note.amount, note.receivable_account, note.payable_account, note.note) == (f"A{number}", 1388, "1510", "2440", "Flexavtal")
    assert (note.counterparty_name, note.counterparty_org_number, note.generated_at) == ("Exempel Energi AB", "5599887766", TODAY)

    # The settled customer invoice drops its stale match suggestions; the part-paid supplier invoice keeps them.
    assert await rows(
      session, "SELECT potential_invoice_id, potential_supplier_invoice_id FROM transactions WHERE company_id = :c ORDER BY 2 NULLS FIRST", c=c
    ) == [(None, None), (None, pair.supplier_invoice_id)]
    [paid] = world.emitted.of("invoice.paid")
    assert (paid.payment_amount, paid.payment_date, paid.invoice["status"]) == (1388, "2026-09-30", "paid")
    assert world.emitted.of("supplier_invoice.paid") == []
    assert world.released == [{"company": c, "user": world.s.user_id, "invoiceId": str(pair.invoice_id), "entryDate": "2026-09-30", "trigger": "payment"}]

  async def test_the_note_settles_the_remainder_when_the_issue_verifikat_booked_the_ore(self, world: World) -> None:
    await set_session_context(world.session, DBContext())
    s = await seed_company(world.session)
    pair = await rounded_pair(world.session, s, "999.75", 1000)
    await set_session_context(world.session, DBContext(user_id=s.user_id, company_id=s.company_id, actor_type="user"))
    ours = replace(world, s=s)
    # The preview knows it too: no second 3740 line.
    assert (await ours.book(dry_run=True, pair=pair, amount=d(1000))).preview["invoice"]["ore_rounding"] == 0
    outcome = await ours.book(pair=pair, amount=d(1000), setoff_date="2026-09-30")
    assert outcome.ok, outcome
    [note] = world.notes
    assert (note.amount, note.ore_rounding) == (1000, 0)
    assert (note.invoice.remaining_before, note.invoice.applied, note.invoice.remaining_after) == (d("999.75"), d("999.75"), 0)

  async def test_the_note_says_the_ore_the_booking_booked_not_the_plan_read_before_it(self, world: World, door: Any) -> None:
    await run(world.session, "UPDATE invoices SET total = 999.75, remaining_amount = 999.75 WHERE id = :id", id=world.pair.invoice_id)
    issue_id = str(await scalar(world.session, "SELECT journal_entry_id FROM invoices WHERE id = :id", id=world.pair.invoice_id))
    planned = await world.book(dry_run=True, amount=d(1000))
    assert planned.preview["invoice"]["ore_rounding"] == -0.25
    door(answer_of(world, issue_id))
    assert (await world.book(amount=d(1000), setoff_date="2026-09-30")).ok
    assert world.notes[0].ore_rounding == 0

  async def test_takes_the_next_ordinal_for_a_pair_that_was_set_off_before(self, world: World) -> None:
    ids = [(await world.book(amount=d(amount))).data["setoff_id"] for amount in (100, 200, 1088)]
    pair = (str(world.pair.invoice_id), str(world.pair.supplier_invoice_id))
    assert ids == [setoff_id(*pair, ordinal) for ordinal in range(3)]
    assert len(set(ids)) == 3

  async def test_answers_the_bookings_refusal_with_its_code(self, world: World, door: Any, bucket: FakeBucket) -> None:
    details = {"supplier_invoice_id": world.pair.supplier_invoice_id, "amount": Decimal("1.5")}
    door({"ok": False, "code": "SETOFF_PAYMENT_IN_FLIGHT", "details": details})
    assert await world.book() == OperationOutcome(
      ok=False, code="SETOFF_PAYMENT_IN_FLIGHT", details={"supplier_invoice_id": str(world.pair.supplier_invoice_id), "amount": 1.5}
    )
    assert bucket.calls["upload"] == []

  @pytest.mark.parametrize(
    ("error", "code"),
    [
      (BookkeepingDatabaseError("create_draft", "duplicate key", "23505"), "SETOFF_RACE"),
      (pg_failure("duplicate key", "23505"), "SETOFF_RACE"),
      (pg_failure("boom", "XX000"), "SETOFF_BOOKING_FAILED"),
      (RuntimeError("boom"), "SETOFF_BOOKING_FAILED"),
    ],
  )
  async def test_answers_a_unique_violation_as_a_race_and_any_other_error_as_a_failed_booking(
    self, world: World, door: Any, error: Exception, code: str
  ) -> None:
    door(error)
    assert await world.book() == OperationOutcome(ok=False, code=code)

  async def test_a_double_click_races_on_the_live_voucher_index(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    assert (await world.book(amount=d(100))).ok

    async def none(*_: Any) -> int:
      return 0

    monkeypatch.setattr(counterparty_setoff, "count_pair_setoffs", none)
    assert await world.book(amount=d(100)) == OperationOutcome(ok=False, code="SETOFF_RACE")
    assert await world.vouchers() == 1

  async def test_stops_before_any_number_when_the_event_cannot_be_recorded_strict(self, world: World, monkeypatch: pytest.MonkeyPatch, door: Any) -> None:
    calls = door(AssertionError("the booking was asked"))
    monkeypatch.setattr(settings, "POSTING_EVENTS", "strict")

    def refuse(*_: Any) -> Any:
      raise RuntimeError("strict")

    monkeypatch.setattr(counterparty_setoff, "counterparty_setoff_business_event", refuse)
    assert await world.book() == OperationOutcome(ok=False, code="SETOFF_BOOKING_FAILED")
    assert calls == []

  async def test_records_the_one_event_of_the_setoff_and_links_it_to_the_verifikat(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "strict")
    outcome = await world.book(setoff_date="2026-09-30")
    assert outcome.ok, outcome
    [event] = await rows(
      world.session,
      """SELECT e.kind, e.occurred_on::text, e.subject_type, e.subject_id::text, e.party_type, e.party_id::text, e.amount, e.amount_sek, e.evidence,
                l.journal_entry_id::text
           FROM business_events e JOIN business_event_entries l ON l.business_event_id = e.id WHERE e.company_id = :c""",
      c=world.s.company_id,
    )
    assert event == (
      "counterparty.set_off",
      "2026-09-30",
      "invoice",
      str(world.pair.invoice_id),
      "party",
      str(world.pair.party_id),
      1388,
      1388,
      {"link_basis": "user_created"},
      outcome.data["journal_entry_id"],
    )

  async def test_keeps_the_booking_and_warns_when_the_note_cannot_be_archived(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*_: Any) -> Any:
      raise RuntimeError("storage down")

    monkeypatch.setattr(document_service, "upload_document", fail)
    outcome = await world.book()
    assert outcome.ok
    assert outcome.data["underlag_document_id"] is None
    assert [warning["code"] for warning in outcome.warnings] == ["SETOFF_UNDERLAG_NOT_ARCHIVED"]
    assert await world.vouchers() == 1


async def test_the_dossiers_route_previews_and_books_a_setoff(
  client: httpx.AsyncClient,
  session: AsyncSession,
  user: User,
  monkeypatch: pytest.MonkeyPatch,
  bucket: FakeBucket,
) -> None:
  monkeypatch.setattr(settings, "COUNTERPARTY_SETOFF_ENABLED", "1")
  s = await seed_company(session)
  await run(session, "INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, 'owner')", c=s.company_id, u=user.id)
  await run(
    session,
    """INSERT INTO user_preferences (user_id, active_company_id) VALUES (:u, :c)
       ON CONFLICT (user_id) DO UPDATE SET active_company_id = EXCLUDED.active_company_id""",
    c=s.company_id,
    u=user.id,
  )
  pair = await insert_pair(session, s)
  body = {"invoice_id": str(pair.invoice_id), "supplier_invoice_id": str(pair.supplier_invoice_id), "setoff_date": "2026-09-30"}
  url = f"/parties/{pair.party_id}"
  preview = await client.post(f"{url}/setoffs", json={**body, "dry_run": True})
  assert (preview.status_code, preview.json()["data"]["net"]) == (200, {"direction": "we_pay", "amount": 3116})
  booked = await client.post(f"{url}/setoffs", json=body)
  assert (booked.status_code, booked.json()["warnings"]) == (201, []), booked.text
  again = await client.post(f"{url}/setoffs", json=body)
  assert (again.status_code, again.json()["error"]["code"]) == (409, "SETOFF_INVOICE_NOT_OPEN")
  items = (await client.get(f"{url}/open-items")).json()["data"]
  assert (items["receivables"], items["totals"][0]["net"], items["setoffs"][0]["setoff_id"]) == ([], -3116, booked.json()["data"]["setoff_id"])
