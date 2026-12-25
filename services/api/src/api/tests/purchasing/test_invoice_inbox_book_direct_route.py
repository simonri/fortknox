"""Port of book-direct-route.test.ts (42 cases, src/extensions/general/invoice-inbox/__tests__): POST
/items/:id/book-direct, an underlag booked straight to a verifikat on the person's own rows.

The rows are real and only the engine is replaced: its create_journal_entry answers a posted verifikat of the company
(the links' foreign keys) and `after_post` runs a competing booking between the posting and the door's own writes, where
the TS queued an answer for a compare-and-set that matched no row. What the TS read off the queued client's calls is read
off the rows here: the claim, the bank row's link, the document's link and their basis. The agent module's collaborators
the TS mocked (the pair guard, the paired receipt's follow-up, the suggestion log) are replaced on api.agent.service.

The door's rules at the pin are lib/operations/inbox-book-direct.ts, agent's module: every case past the
body's own 400s waits for that stub.
"""

import json
from collections.abc import Awaitable, Callable
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent import service as agent
from api.bookkeeping import engine
from api.models.user import User
from api.reports import vat_revenue_accounts
from api.settings import settings
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import insert_cash_account, insert_document, insert_inbox_item, insert_transaction, replica
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.test_import_vat_base import dynamic_with
from api.tests.purchasing.conftest import fetch_row
from api.tests.purchasing.inbox_harness import body_of, make_ctx, make_request, route
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

pytestmark = pytest.mark.asyncio

NEEDS_DOOR = pytest.mark.needs_stub("api.agent.service.book_inbox_item_directly")

PERIOD_UUID = "00000000-0000-4000-8000-000000000010"


def line(account: str, debit: float, credit: float) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit}


VALID_BODY: dict[str, Any] = {
  "fiscal_period_id": PERIOD_UUID,
  "entry_date": "2026-05-14",
  "description": "Kvitto från Spotify",
  "lines": [line("6540", 79.2, 0), line("2641", 19.8, 0), line("1930", 0, 99)],
}

WA_CONTEXT = {
  "channel": "whatsapp",
  "caption": "Kvitto lunch",
  "representation": {
    "participants": [{"name": "Anna Berg", "company": "Volvo"}, {"name": "Jakob W", "company": None}],
    "purpose": "uppföljning av avtal",
    "event_date": None,
    "raw_answer": "Anna Berg Volvo och jag, uppföljning av avtal",
    "answered_at": "2026-08-01T12:00:00Z",
  },
}

# The document total in the kronor columns. The first is the shape that was reported: no cost line, the bank credited
# with no bank row behind it.
FACE_OWNER_AND_BANK = [line("2893", 100, 0), line("1930", 0, 100)]
FACE_COST_AND_BANK = [line("6540", 100, 0), line("1930", 0, 100)]
# Reverse charge worked out on the foreign figure: the total sits on the cost line and on the owner's account.
FACE_WITH_REVERSE_CHARGE = [line("6540", 100, 0), line("2645", 25, 0), line("2614", 0, 25), line("2893", 0, 100)]
# Kronor typed by hand.
SEK_PRIVATE_OUTLAY = [line("6540", 1150, 0), line("2645", 287.5, 0), line("2614", 0, 287.5), line("2893", 0, 1150)]
SEK_AGAINST_BANK = [line("6540", 1150, 0), line("1930", 0, 1150)]


def extraction(currency: str | None, total: float | None = 100) -> dict[str, Any]:
  """The stored extraction (InvoiceExtractionResult), as the jsonb column holds it."""
  return {
    "supplier": {"name": "Example Inc", "orgNumber": None, "vatNumber": None, "address": None, "bankgiro": None, "plusgiro": None},
    "invoice": {
      "invoiceNumber": "R-1",
      "invoiceDate": "2026-05-14",
      "dueDate": None,
      "paymentReference": None,
      **({} if currency is None else {"currency": currency}),
    },
    "lineItems": [],
    "totals": {"subtotal": None, "vatAmount": 0, "total": total},
    "vatBreakdown": [],
    "confidence": 1,
  }


class Fake:
  """A mocked collaborator (vi.fn()): its calls recorded, `result` answered."""

  def __init__(self, result: Any = None) -> None:
    self.result = result
    self.calls: list[tuple[Any, ...]] = []

  async def __call__(self, *args: Any, **kwargs: Any) -> Any:
    self.calls.append((*args, *kwargs.values()))
    return self.result


class Door:
  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user = session, company, user
    self.entries: list[dict[str, Any]] = []
    self.entry_ids: list[str] = []
    self.reversed: list[str] = []
    self.engine_error: Exception | None = None
    self.after_post: Callable[[], Awaitable[Any]] | None = None
    self.pair_guard = Fake(None)
    self.follow_receipt = Fake({"status": "no_receipt"})
    self.inbox_decision = Fake(None)
    self.bank_decision = Fake(None)

    async def create_journal_entry(_session: Any, company_id: Any, user_id: Any, input_: dict[str, Any], *_a: Any, **_k: Any) -> dict[str, Any]:
      assert (str(company_id), str(user_id)) == (str(company), str(user.id))
      self.entries.append(input_)
      if self.engine_error is not None:
        raise self.engine_error
      posted = [(row["account_number"], Decimal(str(row["debit_amount"])), Decimal(str(row["credit_amount"]))) for row in input_["lines"]]
      self.entry_ids.append(str(await posted_entry(session, company, user, posted)))
      if self.after_post is not None:
        await self.after_post()
      return {"id": self.entry_ids[-1], "voucher_series": "A", "voucher_number": 42, "lines": [dict(row) for row in input_["lines"]]}

    async def reverse_entry(_session: Any, company_id: Any, user_id: Any, entry_id: Any, *_a: Any, **_k: Any) -> dict[str, Any]:
      assert (str(company_id), str(user_id)) == (str(company), str(user.id))
      self.reversed.append(str(entry_id))
      return {"id": str(uuid4()), "status": "posted"}

    async def snapshot_suggestions(_session: Any, company_id: Any, _transaction_ids: Any) -> dict[str, Any]:
      return {"companyId": str(company_id), "byTransaction": {}}

    monkeypatch.setattr(settings, "POSTING_EVENTS", "")
    monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
    monkeypatch.setattr(engine, "reverse_entry", reverse_entry)
    monkeypatch.setattr(agent, "refuse_when_pair_booked", self.pair_guard, raising=False)
    monkeypatch.setattr(agent, "follow_paired_receipt", self.follow_receipt, raising=False)
    monkeypatch.setattr(agent, "record_inbox_decision", self.inbox_decision)
    monkeypatch.setattr(agent, "snapshot_suggestions", snapshot_suggestions, raising=False)
    monkeypatch.setattr(agent, "record_decisions", self.bank_decision, raising=False)
    # The company's VAT account classification (reports), read by the importmoms guard: the BAS map alone.
    monkeypatch.setattr(vat_revenue_accounts, "fetch_dynamic_vat_accounts", Fake(dynamic_with()))

  async def item(self, *, channel_context: dict[str, Any] | None = None, extracted: dict[str, Any] | None = None, **columns: Any) -> str:
    """An inbox item; one with a channel context came in over WhatsApp."""
    if channel_context is not None:
      columns.setdefault("source", "whatsapp")
    item_id = str(await insert_inbox_item(self.session, self.company, self.user.id, **columns))
    await self.session.execute(
      text("UPDATE invoice_inbox_items SET channel_context = CAST(:cc AS jsonb), extracted_data = COALESCE(CAST(:ex AS jsonb), extracted_data) WHERE id = :id"),
      {
        "cc": None if channel_context is None else json.dumps(channel_context),
        "ex": None if extracted is None else json.dumps(extracted),
        "id": item_id,
      },
    )
    return item_id

  async def document(self) -> str:
    return str(await insert_document(self.session, self.company, self.user.id))

  async def bank_row(self, amount: int = -99, **columns: Any) -> str:
    return str(await insert_transaction(self.session, self.company, self.user.id, amount=amount, tx_date=date(2026, 5, 14), **columns))

  async def other_entry(self, status: str = "posted") -> str:
    """A verifikat another booking made."""
    entry_id = str(await posted_entry(self.session, self.company, self.user))
    if status != "posted":
      async with replica(self.session):
        await self.session.execute(text("UPDATE journal_entries SET status = :s WHERE id = :id"), {"s": status, "id": entry_id})
    return entry_id

  async def point(self, table: str, row_id: str, column: str, value: str) -> None:
    async with replica(self.session):
      await self.session.execute(text(f"UPDATE {table} SET {column} = :v WHERE id = :id"), {"v": value, "id": row_id})

  async def book(self, item_id: str, body: dict[str, Any] | None = None, **overrides: Any) -> Response:
    ctx, _, _ = make_ctx(self.session, self.company, self.user.id)
    payload = {**(VALID_BODY if body is None else body), **overrides}
    return await route("POST", "/items/:id/book-direct")(make_request("POST", f"/items/{item_id}/book-direct", payload, query={"_id": item_id}), ctx)

  async def expect_item_open(self, item_id: str) -> None:
    assert (await fetch_row(self.session, "invoice_inbox_items", item_id))["created_journal_entry_id"] is None

  async def document_link(self, document_id: str) -> tuple[str | None, str | None, Any]:
    row = await fetch_row(self.session, "document_attachments", document_id)
    return None if row["journal_entry_id"] is None else str(row["journal_entry_id"]), row["link_basis"], row["link_evidence"]


@pytest.fixture
def door(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Door:
  return Door(session, company, user, monkeypatch)


def error_of(response: Response) -> dict[str, Any]:
  return body_of(response)["error"]


class TestTheDoorToTheSharedRules:
  """Python-only: what the route hands api.agent.service.book_inbox_item_directly and what it answers."""

  async def test_answers_the_booking_or_the_refusal_as_given(self, door: Door, monkeypatch: pytest.MonkeyPatch) -> None:
    item, tx = str(uuid4()), str(uuid4())
    booked = Fake({"ok": True, "journal_entry": {"id": "je-1"}, "transaction_id": tx})
    monkeypatch.setattr(agent, "book_inbox_item_directly", booked)
    response = await door.book(item, transaction_id=tx)
    assert (response.status_code, body_of(response)) == (200, {"data": {"journal_entry": {"id": "je-1"}, "inbox_item_id": item, "transaction_id": tx}})
    [(ctx, asked, body, request_id)] = booked.calls
    assert (ctx.company_id, ctx.user_id, asked, str(body["transaction_id"]), request_id) == (door.company, door.user.id, item, tx, "req_test")

    refusal = Response(status_code=409)
    booked.result = {"ok": False, "response": refusal}
    assert await door.book(item) is refusal


class TestBookDirectRefusals:
  async def test_returns_400_when_body_is_invalid(self, door: Door) -> None:
    assert (await door.book(str(uuid4()), {"fiscal_period_id": "not-a-uuid"})).status_code == 400

  @NEEDS_DOOR
  async def test_returns_404_when_inbox_item_not_found(self, door: Door) -> None:
    assert (await door.book(str(uuid4()))).status_code == 404

  @NEEDS_DOOR
  async def test_returns_409_when_item_already_linked_to_a_supplier_invoice(self, door: Door) -> None:
    item = await door.item()
    await door.point("invoice_inbox_items", item, "created_supplier_invoice_id", str(uuid4()))
    assert (await door.book(item)).status_code == 409

  @NEEDS_DOOR
  async def test_returns_409_when_item_already_has_a_journal_entry(self, door: Door) -> None:
    item = await door.item()
    await door.point("invoice_inbox_items", item, "created_journal_entry_id", await door.other_entry())
    assert (await door.book(item)).status_code == 409

  @NEEDS_DOOR
  async def test_refuses_an_item_whose_other_half_is_booked_already_naming_that_verifikat(self, door: Door) -> None:
    document = await door.document()
    item = await door.item(document_id=document)
    message = "Kvittot från samma köp är redan bokfört på verifikat A66. Lägg till det här underlaget där i stället, så bokförs köpet inte två gånger."
    details = {
      "inbox_item_id": item,
      "sibling_item_id": "item-receipt",
      "sibling_kind": "receipt",
      "journal_entry_id": "je-66",
      "voucher": "A66",
      "supplier_invoice_id": None,
    }
    door.pair_guard.result = {
      "ok": False,
      "code": "INBOX_ITEM_PAIR_ALREADY_BOOKED",
      "details": details,
      "messageSv": message,
      "messageEn": "The receipt from the same purchase is booked already on voucher A66. Add this document there instead, so the purchase is not booked twice.",
    }
    response = await door.book(item)
    assert response.status_code == 409
    error = error_of(response)
    assert (error["code"], error["message"], error["details"]) == ("INBOX_ITEM_PAIR_ALREADY_BOOKED", message, details)
    [(_, company_id, asked)] = door.pair_guard.calls
    assert (str(company_id), str(asked)) == (str(door.company), item)
    assert door.entries == []
    assert (await door.document_link(document))[0] is None

  @NEEDS_DOOR
  async def test_refuses_importmoms_with_no_ruta_50_line_before_anything_is_posted(self, door: Door) -> None:
    """#83: a company's own mall with its fiktiv moms on 2615 beside an EU purchase on 4515."""
    document = await door.document()
    item = await door.item(document_id=document)
    response = await door.book(item, lines=[line("4515", 1000, 0), line("2645", 250, 0), line("2615", 0, 250), line("2820", 0, 1000)])
    assert response.status_code == 400
    error = error_of(response)
    assert (error["code"], error["details"]) == ("IMPORT_VAT_WITHOUT_BASE", {"import_vat_accounts": ["2615"]})
    assert "2614, 2624 eller 2634" in error["message"]
    assert door.entries == []
    assert (await door.document_link(document))[0] is None

  @NEEDS_DOOR
  async def test_refuses_with_the_voucher_warnings_before_anything_is_posted_passing_the_confirmed_codes_on(self, door: Door) -> None:
    item = await door.item(document_id=await door.document())
    above_rate = [line("6540", 60, 0), line("2641", 39, 0), line("1930", 0, 99)]
    response = await door.book(item, lines=above_rate, acknowledged_warnings=["REVERSE_CHARGE_ONE_SIDED"])
    assert response.status_code == 409
    error = error_of(response)
    assert error["code"] == "VOUCHER_NEEDS_CONFIRMATION"
    assert [warning["code"] for warning in error["details"]["warnings"]] == ["INPUT_VAT_ABOVE_RATE"]
    assert door.entries == []
    assert (await door.book(item, lines=above_rate, acknowledged_warnings=["INPUT_VAT_ABOVE_RATE"])).status_code == 200

  async def test_rejects_a_malformed_line_dimensions_bag_with_400_before_booking(self, door: Door) -> None:
    lines = [{**line("6540", 99, 0), "dimensions": {"projekt": "P001"}}, line("1930", 0, 99)]
    assert (await door.book(await door.item(), lines=lines)).status_code == 400
    assert door.entries == []

  @NEEDS_DOOR
  async def test_returns_404_when_transaction_id_is_provided_but_not_found(self, door: Door) -> None:
    assert (await door.book(await door.item(), transaction_id=str(uuid4()))).status_code == 404
    assert door.entries == []

  @NEEDS_DOOR
  async def test_returns_409_when_transaction_is_already_booked(self, door: Door) -> None:
    tx = await door.bank_row()
    await door.point("transactions", tx, "journal_entry_id", await door.other_entry())
    assert (await door.book(await door.item(), transaction_id=tx)).status_code == 409
    assert door.entries == []

  @NEEDS_DOOR
  async def test_returns_409_when_the_bank_row_is_already_booked_through_a_voucher_link(self, door: Door) -> None:
    """A bulk-booked or split row carries a NULL pointer and is booked through a bank_line voucher link. Checking only
    the pointer let Bokför direkt post a second verifikat for the same bank row."""
    tx, bulk = await door.bank_row(), await door.other_entry()
    async with replica(door.session):
      await door.session.execute(
        text("""
          INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
          VALUES (:u, :c, :t, :j, 99, 'bank_line')
        """),
        {"u": door.user.id, "c": door.company, "t": tx, "j": bulk},
      )
    response = await door.book(await door.item(), transaction_id=tx)
    assert response.status_code == 409
    error = error_of(response)
    assert error["code"] == "TRANSACTION_ALREADY_CATEGORIZED"
    assert error["details"] == {"journal_entry_id": bulk, "via": "link"}
    assert door.entries == []


class TestBookDirect:
  @NEEDS_DOOR
  async def test_books_a_standalone_entry_and_links_the_document(self, door: Door) -> None:
    document = await door.document()
    item = await door.item(document_id=document)
    response = await door.book(item)
    assert response.status_code == 200
    data = body_of(response)["data"]
    assert (data["journal_entry"]["id"], data["transaction_id"]) == (door.entry_ids[0], None)
    [input_] = door.entries
    assert (input_["source_type"], input_["source_id"], input_["fiscal_period_id"]) == ("inbox_item", item, PERIOD_UUID)
    assert await door.document_link(document) == (door.entry_ids[0], "user_created", None)
    assert str((await fetch_row(door.session, "invoice_inbox_items", item))["created_journal_entry_id"]) == door.entry_ids[0]

  @NEEDS_DOOR
  async def test_the_receipt_it_came_with_follows_it(self, door: Door) -> None:
    """The standalone case's last assertion: on the server, in the company, as the person, after the door's own writes."""
    item = await door.item(document_id=await door.document())
    assert (await door.book(item)).status_code == 200
    [(ctx, booked)] = door.follow_receipt.calls
    assert (str(ctx.company_id), str(ctx.user_id), str(booked)) == (str(door.company), str(door.user.id), item)

  @NEEDS_DOOR
  async def test_answers_the_booking_even_when_the_receipt_cannot_follow(self, door: Door) -> None:
    door.follow_receipt.result = {"status": "failed", "code": "UNKNOWN_ERROR"}
    response = await door.book(await door.item(document_id=await door.document()))
    assert response.status_code == 200
    assert body_of(response)["data"]["journal_entry"]["id"] == door.entry_ids[0]
    assert len(door.follow_receipt.calls) == 1

  @NEEDS_DOOR
  async def test_records_the_underlag_decision_with_the_total_and_vat_it_booked_and_no_bank_line(self, door: Door) -> None:
    document = await door.document()
    item = await door.item(document_id=document)
    assert (await door.book(item)).status_code == 200
    [(_, snapshot, booking, user_id, checks)] = door.inbox_decision.calls
    assert (str(snapshot["inboxItemId"]), str(snapshot["documentId"])) == (item, document)
    assert str(booking["journal_entry_id"]) == door.entry_ids[0]
    assert {field: float(value) for field, value in booking["fields"].items()} == {"total": 99, "vat_amount": 19.8}
    assert str(user_id) == str(door.user.id)
    assert checks == [{"id": "already_booked", "result": "pass", "detail": None}, {"id": "currency", "result": "pass", "detail": None}]
    assert door.bank_decision.calls == []

  @NEEDS_DOOR
  async def test_records_nothing_when_the_verifikat_is_refused(self, door: Door) -> None:
    door.engine_error = RuntimeError("locked")
    item = await door.item(document_id=await door.document())
    assert (await door.book(item)).status_code == 400
    assert len(door.entries) == 1
    assert door.inbox_decision.calls == []
    await door.expect_item_open(item)

  @NEEDS_DOOR
  async def test_posts_each_line_with_its_own_dimensions_bag(self, door: Door) -> None:
    """The dialog tags lines one by one."""
    lines = [{**line("6540", 79.2, 0), "dimensions": {"1": "KS01", "6": "P001"}}, line("2641", 19.8, 0), line("1930", 0, 99)]
    assert (await door.book(await door.item(), lines=lines)).status_code == 200
    assert [posted.get("dimensions") for posted in door.entries[0]["lines"]] == [{"1": "KS01", "6": "P001"}, None, None]

  @NEEDS_DOOR
  async def test_books_with_transaction_link(self, door: Door) -> None:
    """source_type=bank_transaction, source_id=transaction.id."""
    item, tx = await door.item(document_id=await door.document()), await door.bank_row()
    response = await door.book(item, transaction_id=tx)
    assert response.status_code == 200
    assert body_of(response)["data"]["transaction_id"] == tx
    [input_] = door.entries
    assert (input_["source_type"], input_["source_id"]) == ("bank_transaction", tx)
    [context] = input_["bank_booking_context"]
    assert (context["transaction_id"], context["cash_account_id"], context["amount"], context["currency"], context["settlement_account"]) == (
      tx,
      None,
      -99,
      "SEK",
      "1930",
    )
    booked = await fetch_row(door.session, "transactions", tx)
    assert (str(booked["journal_entry_id"]), booked["is_business"], booked["category"]) == (door.entry_ids[0], True, "uncategorized")

  @NEEDS_DOOR
  async def test_the_bank_line_it_settles_is_a_decision_too(self, door: Door) -> None:
    """The transaction link case's decision."""
    tx = await door.bank_row()
    assert (await door.book(await door.item(document_id=await door.document()), transaction_id=tx)).status_code == 200
    [(_, snapshot, [decision], user_id)] = door.bank_decision.calls
    assert (snapshot["companyId"], str(user_id)) == (str(door.company), str(door.user.id))
    assert (str(decision["transactionId"]), str(decision["final"]["journal_entry_id"])) == (tx, door.entry_ids[0])

  @NEEDS_DOOR
  @pytest.mark.parametrize("proposed", [True, False], ids=["the proposed bank row records the proposing rule", "another bank row records none"])
  async def test_booking_the_proposed_bank_row_keeps_the_rule_as_link_evidence(self, door: Door, proposed: bool) -> None:
    """Booking the bank row the item's bank_match proposed is how a receipt's proposal is accepted: the links keep the
    rule that proposed the pair."""
    tx, other, document = await door.bank_row(), await door.bank_row(), await door.document()
    item = await door.item(document_id=document, bank_match_transaction_id=tx if proposed else other, bank_match_basis="rule_amount_date")
    assert (await door.book(item, transaction_id=tx)).status_code == 200
    evidence = {"rule_id": "inbox_bank_match:rule_amount_date"} if proposed else None
    booked = await fetch_row(door.session, "transactions", tx)
    assert (str(booked["journal_entry_id"]), booked["link_basis"], booked["link_evidence"]) == (door.entry_ids[0], "user_created", evidence)
    assert await door.document_link(document) == (door.entry_ids[0], "user_created", evidence)

  @NEEDS_DOOR
  async def test_keeps_an_existing_match_when_the_caller_omits_transaction_id(self, door: Door) -> None:
    tx = await door.bank_row()
    item = await door.item(document_id=await door.document(), matched_transaction_id=tx)
    assert (await door.book(item)).status_code == 200
    [input_] = door.entries
    assert input_["source_type"] == "inbox_item"
    [context] = input_["bank_booking_context"]
    assert (context["transaction_id"], context["cash_account_id"], context["amount"], context["currency"], context["settlement_account"]) == (
      tx,
      None,
      -99,
      "SEK",
      "1930",
    )
    # The preserved match must also be BOOKED, and the match kept on the item.
    assert str((await fetch_row(door.session, "transactions", tx))["journal_entry_id"]) == door.entry_ids[0]
    assert str((await fetch_row(door.session, "invoice_inbox_items", item))["matched_transaction_id"]) == tx


@NEEDS_DOOR
class TestBookDirectClaims:
  """The bank row and the item are claimed for the verifikat by compare-and-set. A losing verifikat is posted and
  immutable, so it is reversed through the storno service, never deleted, and the item stays unbooked."""

  async def test_books_a_row_whose_pointer_names_a_reversed_verifikat_replacing_exactly_that_pointer(self, door: Door) -> None:
    tx = await door.bank_row()
    await door.point("transactions", tx, "journal_entry_id", await door.other_entry("reversed"))
    assert (await door.book(await door.item(), transaction_id=tx)).status_code == 200
    assert str((await fetch_row(door.session, "transactions", tx))["journal_entry_id"]) == door.entry_ids[0]
    assert door.reversed == []

  async def test_reverses_the_new_verifikat_when_a_concurrent_booking_linked_the_row_first(self, door: Door) -> None:
    tx, winner, document = await door.bank_row(), await door.other_entry(), await door.document()
    item = await door.item(document_id=document)
    door.after_post = lambda: door.point("transactions", tx, "journal_entry_id", winner)
    response = await door.book(item, transaction_id=tx)
    assert response.status_code == 409
    assert error_of(response)["code"] == "TX_CATEGORIZE_RACE"
    assert door.reversed == door.entry_ids
    assert str((await fetch_row(door.session, "transactions", tx))["journal_entry_id"]) == winner
    assert (await door.document_link(document))[0] is None
    await door.expect_item_open(item)

  async def test_reverses_the_new_verifikat_when_the_transaction_link_fails(self, door: Door) -> None:
    tx, item = await door.bank_row(), await door.item()
    door.after_post = lambda: refuse_writes(door.session, "transactions", column="journal_entry_id")
    assert (await door.book(item, transaction_id=tx)).status_code >= 400
    assert len(door.entry_ids) == 1
    assert door.reversed == door.entry_ids
    await door.expect_item_open(item)

  async def test_claims_the_item_only_while_nothing_holds_it(self, door: Door) -> None:
    """accounted#14: two calls for an item with no bank row that both passed the read each kept a verifikat."""
    item = await door.item(document_id=await door.document())
    assert (await door.book(item)).status_code == 200
    claimed = await fetch_row(door.session, "invoice_inbox_items", item)
    assert (str(claimed["created_journal_entry_id"]), claimed["matched_transaction_id"]) == (door.entry_ids[0], None)
    assert door.reversed == []

  @pytest.mark.parametrize("holder", ["created_journal_entry_id", "created_supplier_invoice_id"])
  async def test_reverses_the_new_verifikat_and_answers_409_when_a_concurrent_booking_claimed_the_item_first(self, door: Door, holder: str) -> None:
    document = await door.document()
    item = await door.item(document_id=document)
    winner = await door.other_entry() if holder == "created_journal_entry_id" else str(uuid4())
    door.after_post = lambda: door.point("invoice_inbox_items", item, holder, winner)
    response = await door.book(item)
    assert response.status_code == 409
    assert error_of(response)["code"] == "INBOX_ITEM_ALREADY_BOOKED"
    assert len(door.entry_ids) == 1
    assert door.reversed == door.entry_ids
    # The winner keeps the underlag: the loser never links the document, never records a decision and never releases a
    # claim that is not its own.
    assert (await door.document_link(document))[0] is None
    assert door.inbox_decision.calls == []
    assert str((await fetch_row(door.session, "invoice_inbox_items", item))[holder]) == winner
    # The loser's verifikat is reversed: no receipt follows it.
    assert door.follow_receipt.calls == []

  async def test_releases_its_own_claim_and_reverses_the_verifikat_when_the_claim_write_errors(self, door: Door) -> None:
    document = await door.document()
    item = await door.item(document_id=document)
    door.after_post = lambda: refuse_writes(door.session, "invoice_inbox_items", column="created_journal_entry_id")
    # The TS queued a dropped connection (500); a refused write is the registry's FORBIDDEN.
    assert (await door.book(item)).status_code == 403
    await door.expect_item_open(item)
    assert len(door.entry_ids) == 1
    assert door.reversed == door.entry_ids
    assert (await door.document_link(document))[0] is None


class TestBookDirectChannelContextNotes:
  """The chat answers (representation deltagare + syfte, sender note) reach the verifikat even through callers that
  never saw the chat: an absent notes field defaults to the rendered context."""

  @NEEDS_DOOR
  async def test_defaults_notes_to_the_rendered_channel_context_when_the_request_sends_none(self, door: Door) -> None:
    item = await door.item(document_id=await door.document(), channel_context=WA_CONTEXT)
    assert (await door.book(item)).status_code == 200
    assert door.entries[0]["notes"] == "Representation: Anna Berg (Volvo), Jakob W · Syfte: uppföljning av avtal"

  @NEEDS_DOOR
  async def test_lets_caller_supplied_notes_win_over_the_channel_context(self, door: Door) -> None:
    assert (await door.book(await door.item(channel_context=WA_CONTEXT), notes="Min egen anteckning")).status_code == 200
    assert door.entries[0]["notes"] == "Min egen anteckning"

  @NEEDS_DOOR
  async def test_honors_an_explicitly_cleared_notes_field_instead_of_resurrecting_the_chat_context(self, door: Door) -> None:
    assert (await door.book(await door.item(channel_context=WA_CONTEXT), notes="")).status_code == 200
    assert door.entries[0].get("notes") is None

  @NEEDS_DOOR
  async def test_treats_a_whitespace_only_notes_value_as_cleared(self, door: Door) -> None:
    assert (await door.book(await door.item(channel_context=WA_CONTEXT), notes="   ")).status_code == 200
    assert door.entries[0].get("notes") is None

  @NEEDS_DOOR
  async def test_never_defaults_an_unreviewed_caption_onto_the_verifikat(self, door: Door) -> None:
    item = await door.item(channel_context={"channel": "whatsapp", "caption": "kvittot från igår, Annas sjukbesök, hon betalade"})
    assert (await door.book(item)).status_code == 200
    assert door.entries[0].get("notes") is None

  @NEEDS_DOOR
  async def test_leaves_notes_undefined_when_the_item_has_no_channel_context(self, door: Door) -> None:
    assert (await door.book(await door.item(document_id=await door.document()))).status_code == 200
    assert door.entries[0].get("notes") is None


class TestBookDirectForeignCurrencyUnderlag:
  """crm#1146: the lines are bare numbers the engine stores as SEK. A receipt read as 100 EUR used to be booked from the
  dialog's prefill as 100 kr. Kronor typed by hand are a real booking, with or without a bank row, so the route refuses
  only the bug's own signature: a line that carries the document's foreign total as its kronor amount."""

  @NEEDS_DOOR
  @pytest.mark.parametrize(
    "lines",
    [FACE_OWNER_AND_BANK, FACE_COST_AND_BANK, FACE_WITH_REVERSE_CHARGE],
    ids=[
      "the owner account against the bank, no cost line",
      "cost against the bank",
      "cost against the owner account, with reverse charge on the foreign figure",
    ],
  )
  async def test_refuses_the_document_total_of_a_foreign_underlag_booked_as_kronor(self, door: Door, lines: list[dict[str, Any]]) -> None:
    document = await door.document()
    item = await door.item(document_id=document, extracted=extraction("EUR"))
    response = await door.book(item, lines=lines)
    assert response.status_code == 400
    error = error_of(response)
    assert (error["code"], error["details"]) == ("INBOX_BOOK_DIRECT_FX_FACE_AMOUNT", {"currency": "EUR"})
    # Swedish, names the currency and says what to do next.
    for part in ("underlagets belopp i EUR, inte kronor", "Ange beloppen i kronor", "banktransaktionen"):
      assert part in error["message"]
    assert door.entries == []
    assert (await door.document_link(document))[0] is None
    await door.expect_item_open(item)
    assert door.inbox_decision.calls == []

  @NEEDS_DOOR
  @pytest.mark.parametrize("currency", ["usd", " eur "])
  async def test_reads_the_currency_of_the_underlag_whatever_its_case_and_padding(self, door: Door, currency: str) -> None:
    response = await door.book(await door.item(extracted=extraction(currency)), lines=FACE_OWNER_AND_BANK)
    assert response.status_code == 400
    error = error_of(response)
    assert (error["code"], error["details"]) == ("INBOX_BOOK_DIRECT_FX_FACE_AMOUNT", {"currency": currency.strip().upper()})

  @NEEDS_DOOR
  async def test_refuses_the_document_total_booked_as_kronor_beside_a_bank_row_with_another_amount(self, door: Door) -> None:
    """A bank row does not turn the receipt's figure into kronor: hand-typed and template rows are not tied to the row
    that is picked afterwards."""
    item, tx = await door.item(document_id=await door.document(), extracted=extraction("EUR")), await door.bank_row(-1150)
    response = await door.book(item, lines=FACE_COST_AND_BANK, transaction_id=tx)
    assert response.status_code == 400
    assert error_of(response)["code"] == "INBOX_BOOK_DIRECT_FX_FACE_AMOUNT"
    assert door.entries == []
    assert (await fetch_row(door.session, "transactions", tx))["journal_entry_id"] is None
    await door.expect_item_open(item)

  @NEEDS_DOOR
  async def test_books_kronor_typed_by_hand_against_2893_with_reverse_charge_lines_with_no_bank_row(self, door: Door) -> None:
    """The way a receipt somebody paid privately is booked: no bank row, the owner's account credited, reverse charge on
    the kronor amount."""
    document = await door.document()
    response = await door.book(await door.item(document_id=document, extracted=extraction("EUR")), lines=SEK_PRIVATE_OUTLAY)
    assert response.status_code == 200
    data = body_of(response)["data"]
    assert (data["journal_entry"]["id"], data["transaction_id"]) == (door.entry_ids[0], None)
    [input_] = door.entries
    assert input_["source_type"] == "inbox_item"
    assert [(posted["account_number"], float(posted["debit_amount"]), float(posted["credit_amount"])) for posted in input_["lines"]] == [
      ("6540", 1150, 0),
      ("2645", 287.5, 0),
      ("2614", 0, 287.5),
      ("2893", 0, 1150),
    ]
    assert await door.document_link(document) == (door.entry_ids[0], "user_created", None)

  @NEEDS_DOOR
  async def test_books_kronor_typed_by_hand_against_1930_with_no_bank_row(self, door: Door) -> None:
    assert (await door.book(await door.item(extracted=extraction("EUR")), lines=SEK_AGAINST_BANK)).status_code == 200
    assert door.entries[0]["source_type"] == "inbox_item"

  @NEEDS_DOOR
  async def test_books_a_foreign_underlag_against_its_bank_row_at_the_bank_row_amount(self, door: Door) -> None:
    item, tx = await door.item(document_id=await door.document(), extracted=extraction("EUR")), await door.bank_row(-1150)
    assert (await door.book(item, lines=SEK_AGAINST_BANK, transaction_id=tx)).status_code == 200
    [input_] = door.entries
    assert input_["source_type"] == "bank_transaction"
    [context] = input_["bank_booking_context"]
    assert (context["transaction_id"], context["amount"], context["currency"], context["settlement_account"]) == (tx, -1150, "SEK", "1930")

  @NEEDS_DOOR
  async def test_books_the_document_total_when_the_bank_row_it_is_booked_against_has_that_kronor_amount(self, door: Door) -> None:
    """The bank drew exactly the figure on the receipt: the currency was read wrongly, or the rate was one."""
    item, tx = await door.item(extracted=extraction("EUR")), await door.bank_row(-100)
    assert (await door.book(item, lines=FACE_COST_AND_BANK, transaction_id=tx)).status_code == 200
    assert len(door.entries) == 1

  @NEEDS_DOOR
  async def test_does_not_compare_when_no_total_was_read_from_a_foreign_underlag(self, door: Door) -> None:
    assert (await door.book(await door.item(extracted=extraction("EUR", None)), lines=FACE_COST_AND_BANK)).status_code == 200

  @NEEDS_DOOR
  async def test_refuses_a_foreign_underlag_whose_bank_row_has_no_kronor_amount(self, door: Door) -> None:
    item, tx = await door.item(extracted=extraction("EUR")), await door.bank_row(-100, currency="EUR")
    response = await door.book(item, lines=SEK_AGAINST_BANK, transaction_id=tx)
    assert response.status_code == 400
    error = error_of(response)
    assert (error["code"], error["details"]) == ("TX_MISSING_SEK_VALUE", {"currency": "EUR", "transaction_id": tx})
    assert door.entries == []

  @NEEDS_DOOR
  async def test_books_a_foreign_underlag_against_a_foreign_currency_bank_row_that_stores_its_kronor_amount(self, door: Door) -> None:
    cash = await insert_cash_account(door.session, door.company, ledger_account="1931", currency="EUR")
    tx = await door.bank_row(-100, currency="EUR", amount_sek=-1150, exchange_rate=11.5, cash_account_id=cash)
    response = await door.book(await door.item(extracted=extraction("EUR")), lines=[line("6540", 1150, 0), line("1931", 0, 1150)], transaction_id=tx)
    assert response.status_code == 200
    assert door.entries[0]["bank_booking_context"][0]["settlement_account"] == "1931"
    assert str((await fetch_row(door.session, "transactions", tx))["journal_entry_id"]) == door.entry_ids[0]

  @NEEDS_DOOR
  @pytest.mark.parametrize("currency", ["SEK", "sek", None], ids=["SEK", "lower-case sek", "no currency read from the document"])
  async def test_still_books_a_standalone_verifikat_for_a_sek_underlag_at_its_own_total(self, door: Door, currency: str | None) -> None:
    """A SEK underlag's own total is kronor: VALID_BODY credits the bank with exactly the document total."""
    item = await door.item(document_id=await door.document(), extracted=extraction(currency, 99))
    assert (await door.book(item)).status_code == 200
    assert door.entries[0]["source_type"] == "inbox_item"
