"""The behaviour cases of book/__tests__/route.test.ts (22 of 28) and register-and-settle/__tests__/route.test.ts (10
of 13): the route-level cases run in test_inkorg_routes.py.

Both TS files test the operation behind the route (bookInkorgItem and readInkorgBookingPlan, lib/operations/inkorg-book.ts,
agent.api.21; registerAndSettleInboxItem, lib/operations/inbox-register-and-settle.ts, agent.api.20) with its
collaborators mocked and the planner and the preview token running for real. Every case waits for those stubs
(needs_stub). The collaborators are faked where TARGETS names them; the ones not ported yet have no module of their own,
so they are set on api.agent.service and the porter of the operation points TARGETS at the real homes. The bank row,
the inbox item, the supplier invoice and the verifikat a case reads are rows of the migrated database.
"""

import importlib
import json
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.agent import service as operations
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.documents.conftest import row
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry, insert_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse

pytestmark = pytest.mark.asyncio

BOOK = pytest.mark.needs_stub("api.agent.service.book_inkorg_item")
PLAN = pytest.mark.needs_stub("api.agent.service.read_inkorg_booking_plan")
SETTLE = pytest.mark.needs_stub("api.agent.service.register_and_settle_inbox_item")

# The TS module each mock stood for, and where the fake is set.
TARGETS = {
  "read": "api.agent.service.read_one_click_input",  # lib/operations/inkorg-one-click-read.ts readOneClickInput
  "book_direct": "api.agent.service.book_inbox_item_directly",  # lib/operations/inbox-book-direct.ts bookInboxItemDirectly
  "convert": "api.operations.inbox_convert.convert_inbox_item_to_supplier_invoice",  # lib/operations/inbox-convert.ts
  "settle": "api.agent.service.register_and_settle_inbox_item",  # lib/operations/inbox-register-and-settle.ts
  "pair_guard": "api.agent.service.refuse_when_pair_booked",  # lib/operations/inbox-pair-guard.ts refuseWhenPairBooked
  "create_supplier": "api.agent.service.create_supplier",  # lib/suppliers/create-supplier.ts createSupplier
  "match_supplier": "api.suppliers.match.match_supplier_by_identity",  # lib/suppliers/match-supplier.ts
  "link_supplier": "api.documents.inbox_match.match_inbox_item_supplier",  # lib/documents/inbox-match.ts matchInboxItemSupplier
  "find_period": "api.bookkeeping.engine.find_fiscal_period",  # lib/bookkeeping/engine.ts findFiscalPeriod
  "bank_settle": "api.agent.service.book_supplier_bank_match",  # lib/invoices/book-supplier-bank-match.ts bookSupplierBankMatch
  "read_proposal": "api.documents.inbox_bank_match.read_inbox_bank_match",  # lib/documents/inbox-bank-match.ts readInboxBankMatch
}

ITEM_ID = "6f1c2a40-0000-4000-8000-0000000000a1"
OTHER_TX_ID = "6f1c2a40-0000-4000-8000-0000000000b3"
PERIOD_ID = "6f1c2a40-0000-4000-8000-0000000000e5"
SUPPLIER_ID = "6f1c2a40-0000-4000-8000-0000000000c3"


class Fake:
  """A mocked collaborator: records its calls and answers `result`, or `impl(*args)` when set."""

  def __init__(self, result: Any = None) -> None:
    self.calls: list[tuple[Any, ...]] = []
    self.result = result
    self.impl: Any = None

  async def __call__(self, *args: Any, **kwargs: Any) -> Any:
    self.calls.append(args)
    return self.impl(*args) if self.impl is not None else self.result


class Mocks:
  def __init__(self, monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    self.fakes: dict[str, Fake] = {}
    for name in names:
      module_name, attribute = TARGETS[name].rsplit(".", 1)
      self.fakes[name] = Fake()
      monkeypatch.setattr(importlib.import_module(module_name), attribute, self.fakes[name], raising=False)

  def __getitem__(self, name: str) -> Fake:
    return self.fakes[name]


def reading(**overrides: Any) -> dict[str, Any]:
  return {
    "supplier": {"name": None, "orgNumber": None, "vatNumber": None, "address": None, "bankgiro": None, "plusgiro": None, "iban": None, "bic": None}
    | overrides.get("supplier", {}),
    "invoice": {"invoiceNumber": None, "invoiceDate": None, "dueDate": None, "paymentReference": None, "currency": "SEK"} | overrides.get("invoice", {}),
    "lineItems": [],
    "totals": {"subtotal": None, "vatAmount": None, "total": None} | overrides.get("totals", {}),
    "vatBreakdown": [],
    "confidence": 0.9,
    "documentKind": overrides.get("documentKind"),
  }


# ── POST /inkorg/items/{id}/book, GET /inkorg/items/{id}/booking-plan ─────────────────────────────────────────────


class World:
  """book/__tests__/route.test.ts's beforeEach: Wispr Flow, a US SaaS invoice paid by the receipt it came with."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch, tx_id: str) -> None:
    self.tx_id = tx_id
    self.mocks = Mocks(monkeypatch, "read", "book_direct", "convert", "pair_guard", "create_supplier", "match_supplier", "link_supplier", "find_period")
    operations_settle = Fake()
    monkeypatch.setattr(operations, "register_and_settle_inbox_item", operations_settle)
    self.mocks.fakes["settle"] = operations_settle
    self.wispr: dict[str, Any] = {
      "kind": "supplier_invoice",
      "reading": reading(
        documentKind="supplier_invoice",
        supplier={"name": "Wispr Flow", "address": "2261 Market Street #4512, San Francisco, CA 94114"},
        invoice={"invoiceNumber": "WF-1043", "invoiceDate": "2026-10-13"},
        totals={"subtotal": 150, "vatAmount": 0, "total": 150},
      ),
      "paid_by_receipt": True,
      "receipt_date": "2026-10-13",
      "bank": {"transaction_id": tx_id, "date": "2026-10-14", "amount_sek": -150, "settlement_account": "1930", "source": "proposal"},
      "company": {"vat_registered": True, "cash_method": False, "supplier_invoices": True},
      "category": "expense.software.saas",
      "supplier": None,
      "counterparty_account": None,
      "seller_region_answer": None,
      "invoice_rate": None,
    }
    self.consulting = {
      **self.wispr,
      "reading": reading(
        documentKind="supplier_invoice",
        supplier={"name": "Konsult AB", "orgNumber": "556677-8899"},
        invoice={"invoiceNumber": "F-1001", "invoiceDate": "2026-09-01", "dueDate": "2026-09-30"},
        totals={"subtotal": 1000, "vatAmount": 250, "total": 1250},
      ),
      "paid_by_receipt": False,
      "receipt_date": None,
      "category": "expense.professional_services.consulting",
    }
    self.item = {"id": ITEM_ID, "document_id": "doc-1", "matched_supplier_id": None, "description": "Wispr Flow", "reading": self.wispr["reading"]}
    self.mocks["pair_guard"].result = None
    self.mocks["match_supplier"].result = None
    self.mocks["find_period"].result = PERIOD_ID
    self.mocks["link_supplier"].result = {"ok": True, "data": {}}
    self.loads(self.wispr)
    self.mocks["book_direct"].result = {"ok": True, "journal_entry": {"id": "je-71", "voucher_series": "A", "voucher_number": 71}, "transaction_id": tx_id}

  def __getitem__(self, name: str) -> Fake:
    return self.mocks[name]

  def loads(self, input_: dict[str, Any], item: dict[str, Any] | None = None) -> None:
    self.mocks["read"].impl = None
    self.mocks["read"].result = {"ok": True, "input": input_, "item": item or self.item}

  async def plan(self, client: httpx.AsyncClient, query: str = "") -> httpx.Response:
    return await client.get(f"/inkorg/items/{ITEM_ID}/booking-plan{query}")

  async def token(self, client: httpx.AsyncClient, query: str = "") -> str:
    return (await self.plan(client, query)).json()["data"]["preview_token"]

  async def post(self, client: httpx.AsyncClient, body: dict[str, Any]) -> httpx.Response:
    return await client.post(f"/inkorg/items/{ITEM_ID}/book", json=body)


@pytest_asyncio.fixture
async def world(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, tenant: Seeded) -> World:
  tx_id = await insert_transaction(session, tenant.company_id, tenant.user_id, amount=-150, description="WISPR FLOW")
  return World(monkeypatch, str(tx_id))


def of_tenant(ctx: Any, tenant: Seeded) -> bool:
  return str(ctx.company_id) == str(tenant.company_id)


@BOOK
class TestBookBehaviour:
  async def test_returns_404_for_an_item_that_is_not_the_companys(self, client: httpx.AsyncClient, world: World, tenant: Seeded) -> None:
    world["read"].result = {"ok": False, "code": "INBOX_ITEM_NOT_FOUND"}
    res = await world.post(client, {"preview_token": "pv1." + "a" * 43})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "INBOX_ITEM_NOT_FOUND")
    _, company_id, item_id, *_ = world["read"].calls[0]
    assert (str(company_id), item_id) == (str(tenant.company_id), ITEM_ID)

  async def test_refuses_a_stale_token_with_the_fresh_plan_and_its_token_writing_nothing(self, client: httpx.AsyncClient, world: World) -> None:
    token = await world.token(client)
    # The bank row's amount moved since the plan was read.
    world.loads({**world.wispr, "bank": {**world.wispr["bank"], "amount_sek": -151}})
    res = await world.post(client, {"preview_token": token})
    error = res.json()["error"]
    assert (res.status_code, error["code"]) == (409, "PREVIEW_STALE")
    assert error["details"]["preview_token"] != token
    assert len(error["details"]["preview"]["lines"]) > 0
    assert world["book_direct"].calls == []

  async def test_refuses_a_bank_row_the_plan_no_longer_names(self, client: httpx.AsyncClient, world: World) -> None:
    token = await world.token(client)
    res = await world.post(client, {"preview_token": token, "transaction_id": OTHER_TX_ID})
    assert (res.status_code, res.json()["error"]["code"]) == (409, "INBOX_BANK_MATCH_STALE")
    assert world["book_direct"].calls == []

  async def test_refuses_when_the_other_half_of_the_purchase_is_booked_already(self, client: httpx.AsyncClient, world: World) -> None:
    token = await world.token(client)
    world["pair_guard"].result = {
      "ok": False,
      "code": "INBOX_ITEM_PAIR_ALREADY_BOOKED",
      "details": {
        "inbox_item_id": ITEM_ID,
        "sibling_item_id": "item-2",
        "sibling_kind": "receipt",
        "journal_entry_id": "je-1",
        "voucher": "A66",
        "supplier_invoice_id": None,
      },
      "message_sv": "Kvittot från samma köp är redan bokfört på verifikat A66.",
      "message_en": "The receipt from the same purchase is booked already on voucher A66.",
    }
    res = await world.post(client, {"preview_token": token})
    assert (res.status_code, res.json()["error"]["code"]) == (409, "INBOX_ITEM_PAIR_ALREADY_BOOKED")
    assert "A66" in res.json()["error"]["message"]
    assert world["book_direct"].calls == []

  async def test_answers_422_with_what_to_ask_while_the_plan_asks_something(self, client: httpx.AsyncClient, world: World) -> None:
    world.loads({**world.wispr, "category": None})
    res = await world.post(client, {"preview_token": await world.token(client)})
    assert (res.status_code, res.json()["error"]["code"], res.json()["error"]["details"]["ask"]) == (422, "INKORG_BOOKING_NEEDS_ANSWER", "category")
    assert world["book_direct"].calls == []

  async def test_books_the_wispr_purchase_as_one_verifikat_against_the_bank_row_with_reverse_charge(
    self, client: httpx.AsyncClient, world: World, tenant: Seeded
  ) -> None:
    res = await world.post(client, {"preview_token": await world.token(client), "transaction_id": world.tx_id})
    assert res.status_code == 200
    data = res.json()["data"]
    assert {k: data[k] for k in ("form", "journal_entry_id", "voucher", "supplier_created", "transaction_id")} == {
      "form": "direct",
      "journal_entry_id": "je-71",
      "voucher": "A71",
      "supplier_created": False,
      "transaction_id": world.tx_id,
    }
    _, company_id, date = world["find_period"].calls[0]
    assert (str(company_id), date) == (str(tenant.company_id), "2026-10-13")
    _, item_id, book_body = world["book_direct"].calls[0]
    assert item_id == ITEM_ID
    assert {k: book_body[k] for k in ("fiscal_period_id", "entry_date", "description", "transaction_id")} == {
      "fiscal_period_id": PERIOD_ID,
      "entry_date": "2026-10-13",
      "description": "Wispr Flow",
      "transaction_id": world.tx_id,
    }
    assert [line["account_number"] for line in book_body["lines"]] == ["5420", "1930", "2645", "2614", "4531", "4598"]
    assert world["convert"].calls == []

  async def test_books_with_the_persons_answers_planned_with_the_same_answers(self, client: httpx.AsyncClient, world: World, tenant: Seeded) -> None:
    # The loader takes the person's category over the item's (none here).
    world["read"].impl = lambda _s, _c, _id, answers, *_: {
      "ok": True,
      "input": {**world.wispr, "category": answers.get("purchase_category")},
      "item": world.item,
    }
    token = await world.token(client, "?purchase_category=expense.software.saas")
    assert (await world.post(client, {"preview_token": token, "purchase_category": "expense.software.saas"})).status_code == 200
    _, company_id, item_id, answers, *_ = world["read"].calls[-1]
    assert (str(company_id), item_id, answers) == (str(tenant.company_id), ITEM_ID, {"purchase_category": "expense.software.saas", "seller_region": None})

  async def test_names_a_matched_supplier_on_the_item_it_books_directly(self, client: httpx.AsyncClient, world: World, tenant: Seeded) -> None:
    world.loads({**world.wispr, "supplier": {"id": SUPPLIER_ID, "supplier_type": "non_eu_business", "default_expense_account": None, "payment_terms_days": 30}})
    await world.post(client, {"preview_token": await world.token(client)})
    ctx, item_id, supplier_id = world["link_supplier"].calls[0][:3]
    assert of_tenant(ctx, tenant)
    assert (item_id, supplier_id) == (ITEM_ID, SUPPLIER_ID)

  async def test_refuses_a_date_no_open_period_covers_never_moving_it(self, client: httpx.AsyncClient, world: World) -> None:
    world["find_period"].result = None
    res = await world.post(client, {"preview_token": await world.token(client)})
    assert (res.status_code, res.json()["error"]["code"]) == (400, "NO_OPEN_PERIOD_FOR_DATE")
    assert world["book_direct"].calls == []

  async def test_passes_the_internals_refusal_through_as_it_is_a_locked_period(self, client: httpx.AsyncClient, world: World) -> None:
    world["book_direct"].result = {
      "ok": False,
      "response": JSONResponse({"error": {"code": "PERIOD_LOCKED", "message": "Bokföringen är låst för denna period."}}, status_code=400),
    }
    res = await world.post(client, {"preview_token": await world.token(client)})
    assert (res.status_code, res.json()["error"]["code"]) == (400, "PERIOD_LOCKED")

  async def test_passes_a_voucher_guard_refusal_through_with_the_warnings_to_show_writing_nothing_more(self, client: httpx.AsyncClient, world: World) -> None:
    warnings = [
      {"code": "REVERSE_CHARGE_ONE_SIDED", "message_sv": "Omvänd moms saknar motrad.", "message_en": "Reverse charge has one side only.", "details": {}}
    ]
    world["book_direct"].result = {
      "ok": False,
      "response": JSONResponse(
        {"error": {"code": "VOUCHER_NEEDS_CONFIRMATION", "message": "Läs varningarna.", "details": {"warnings": warnings}}}, status_code=409
      ),
    }
    res = await world.post(client, {"preview_token": await world.token(client)})
    assert (res.status_code, res.json()["error"]["code"], res.json()["error"]["details"]["warnings"]) == (409, "VOUCHER_NEEDS_CONFIRMATION", warnings)
    # The first send acknowledges nothing.
    assert "acknowledged_warnings" not in world["book_direct"].calls[0][2]

  async def test_books_the_same_plan_past_the_warnings_the_person_confirmed(self, client: httpx.AsyncClient, world: World) -> None:
    token = await world.token(client)
    res = await world.post(client, {"preview_token": token, "transaction_id": world.tx_id, "acknowledged_warnings": ["REVERSE_CHARGE_ONE_SIDED"]})
    assert res.status_code == 200
    _, item_id, book_body = world["book_direct"].calls[0]
    assert item_id == ITEM_ID
    assert {k: book_body[k] for k in ("entry_date", "transaction_id", "acknowledged_warnings")} == {
      "entry_date": "2026-10-13",
      "transaction_id": world.tx_id,
      "acknowledged_warnings": ["REVERSE_CHARGE_ONE_SIDED"],
    }

  async def test_still_refuses_a_stale_token_when_warnings_are_acknowledged(self, client: httpx.AsyncClient, world: World) -> None:
    token = await world.token(client)
    world.loads({**world.wispr, "category": "expense.professional_services.consulting"})
    res = await world.post(client, {"preview_token": token, "acknowledged_warnings": ["REVERSE_CHARGE_ONE_SIDED"]})
    assert (res.status_code, res.json()["error"]["code"]) == (409, "PREVIEW_STALE")
    assert world["book_direct"].calls == []

  async def test_registers_an_unpaid_invoice_creating_its_supplier_from_the_reading(
    self, client: httpx.AsyncClient, world: World, tenant: Seeded, session: AsyncSession
  ) -> None:
    je_reg = await insert_posted_journal_entry(session, tenant, voucher_number=72)
    world.loads({**world.consulting, "bank": None}, {**world.item, "description": "Konsult AB", "reading": world.consulting["reading"]})
    world["create_supplier"].result = {"ok": True, "data": {"id": SUPPLIER_ID}, "created": True}
    world["convert"].result = {
      "ok": True,
      "created": True,
      "data": {"invoice": {"id": "si-1", "arrival_number": 3}, "items": [], "registration_journal_entry_id": str(je_reg), "inbox_item_id": ITEM_ID},
    }
    res = await world.post(client, {"preview_token": await world.token(client)})
    assert res.status_code == 200
    data = res.json()["data"]
    assert {k: data[k] for k in ("form", "voucher", "supplier_created", "supplier_id", "supplier_invoice_id")} == {
      "form": "register",
      "voucher": "A72",
      "supplier_created": True,
      "supplier_id": SUPPLIER_ID,
      "supplier_invoice_id": "si-1",
    }
    ctx, supplier = world["create_supplier"].calls[0][:2]
    assert of_tenant(ctx, tenant)
    # The register stores the org number's canonical key.
    assert {k: supplier[k] for k in ("name", "supplier_type", "org_number", "country")} == {
      "name": "Konsult AB",
      "supplier_type": "swedish_business",
      "org_number": "5566778899",
      "country": "SE",
    }
    ctx, item_id, invoice = world["convert"].calls[0][:3]
    assert of_tenant(ctx, tenant)
    assert item_id == ITEM_ID
    assert {k: invoice[k] for k in ("supplier_id", "supplier_invoice_number", "invoice_date", "due_date", "items")} == {
      "supplier_id": SUPPLIER_ID,
      "supplier_invoice_number": "F-1001",
      "invoice_date": "2026-09-01",
      "due_date": "2026-09-30",
      "items": [{"description": "Konsult AB", "amount": 1000, "account_number": "6550", "vat_rate": 0.25}],
    }
    assert world["book_direct"].calls == []

  async def test_uses_a_supplier_card_created_since_the_plan_was_read_never_a_second_one(self, client: httpx.AsyncClient, world: World) -> None:
    world.loads({**world.consulting, "bank": None}, {**world.item, "reading": world.consulting["reading"]})
    token = await world.token(client)
    world["match_supplier"].result = {"supplier_id": SUPPLIER_ID, "matched_on": "org_number"}
    world["convert"].result = {
      "ok": True,
      "created": True,
      "data": {"invoice": {"id": "si-1", "arrival_number": 3}, "items": [], "registration_journal_entry_id": None, "inbox_item_id": ITEM_ID},
    }
    data = (await world.post(client, {"preview_token": token})).json()["data"]
    assert world["create_supplier"].calls == []
    assert (data["supplier_created"], data["supplier_id"]) == (False, SUPPLIER_ID)

  async def test_registers_and_settles_an_invoice_paid_three_weeks_after_its_date(
    self, client: httpx.AsyncClient, world: World, tenant: Seeded, session: AsyncSession
  ) -> None:
    je_reg = await insert_posted_journal_entry(session, tenant, voucher_number=73)
    card = {"id": SUPPLIER_ID, "supplier_type": "swedish_business", "default_expense_account": None, "payment_terms_days": 30}
    world.loads(
      {**world.consulting, "bank": {**world.wispr["bank"], "date": "2026-09-22", "amount_sek": -1250}, "supplier": card},
      {**world.item, "matched_supplier_id": SUPPLIER_ID, "reading": world.consulting["reading"]},
    )
    world["settle"].result = {
      "ok": True,
      "data": {
        "supplier_invoice_id": "si-2",
        "arrival_number": 4,
        "registration_journal_entry_id": str(je_reg),
        "settled": True,
        "invoice_status": "paid",
        "payment_journal_entry_id": "je-pay",
        "settlement_error": None,
      },
      "warnings": [],
    }
    res = await world.post(client, {"preview_token": await world.token(client), "transaction_id": world.tx_id})
    assert res.status_code == 200
    data = res.json()["data"]
    assert {k: data[k] for k in ("form", "voucher", "settled", "supplier_invoice_id", "supplier_created")} == {
      "form": "register_and_settle",
      "voucher": "A73",
      "settled": True,
      "supplier_invoice_id": "si-2",
      "supplier_created": False,
    }
    ctx, item_id, body = world["settle"].calls[0][:3]
    assert of_tenant(ctx, tenant)
    assert item_id == ITEM_ID
    assert body["transaction_id"] == world.tx_id
    assert (body["invoice"]["supplier_id"], body["invoice"]["invoice_date"]) == (SUPPLIER_ID, "2026-09-01")

  # A payment reference on one other live invoice of the supplier is acknowledged in the editor's review step: one
  # click never registers past it.

  def _reference(self, world: World) -> tuple[dict[str, Any], dict[str, Any]]:
    card = {"id": SUPPLIER_ID, "supplier_type": "swedish_business", "default_expense_account": None, "payment_terms_days": 30}
    with_reference = reading(
      documentKind="supplier_invoice",
      supplier={"name": "Konsult AB", "orgNumber": "556677-8899"},
      invoice={"invoiceNumber": "F-1002", "invoiceDate": "2026-09-01", "dueDate": "2026-09-30", "paymentReference": "1234567897"},
      totals={"subtotal": 1000, "vatAmount": 250, "total": 1250},
    )
    unpaid = {**world.consulting, "reading": with_reference, "bank": None, "supplier": card}
    item = {**world.item, "matched_supplier_id": SUPPLIER_ID, "description": "Konsult AB", "reading": with_reference}
    world["convert"].result = {
      "ok": True,
      "created": True,
      "data": {"invoice": {"id": "si-1", "arrival_number": 3}, "items": [], "registration_journal_entry_id": None, "inbox_item_id": ITEM_ID},
    }
    return unpaid, item

  async def test_reference_registers_in_one_click_while_no_other_invoice_carries_the_reference(self, client: httpx.AsyncClient, world: World) -> None:
    unpaid, item = self._reference(world)
    world.loads(unpaid, item)
    assert (await world.post(client, {"preview_token": await world.token(client)})).status_code == 200
    _, item_id, invoice = world["convert"].calls[0][:3]
    assert (item_id, invoice["payment_reference"]) == (ITEM_ID, "1234567897")

  @PLAN
  async def test_reference_answers_the_plan_with_the_editor_asked_for_and_refuses_the_booking_with_nothing_registered(
    self, client: httpx.AsyncClient, world: World
  ) -> None:
    unpaid, item = self._reference(world)
    world.loads({**unpaid, "reference_to_acknowledge": True}, item)
    planned = (await world.plan(client)).json()["data"]
    assert {k: planned["plan"][k] for k in ("form", "ask", "reason")} == {"form": "register", "ask": "editor", "reason": "payment_reference_reused"}
    res = await world.post(client, {"preview_token": planned["preview_token"]})
    assert (res.status_code, res.json()["error"]["code"]) == (422, "INKORG_BOOKING_NEEDS_ANSWER")
    assert {k: res.json()["error"]["details"][k] for k in ("ask", "reason")} == {"ask": "editor", "reason": "payment_reference_reused"}
    assert world["convert"].calls == []

  @PLAN
  async def test_reference_refuses_an_invoice_paid_later_the_same_way_nothing_registered_nothing_settled(self, client: httpx.AsyncClient, world: World) -> None:
    unpaid, item = self._reference(world)
    world.loads({**unpaid, "reference_to_acknowledge": True, "bank": {**world.wispr["bank"], "date": "2026-09-22", "amount_sek": -1250}}, item)
    planned = (await world.plan(client)).json()["data"]
    assert {k: planned["plan"][k] for k in ("form", "ask")} == {"form": "register_and_settle", "ask": "editor"}
    assert (await world.post(client, {"preview_token": planned["preview_token"], "transaction_id": world.tx_id})).status_code == 422
    assert (world["settle"].calls, world["convert"].calls) == ([], [])

  async def test_reference_refuses_a_click_on_a_plan_read_before_the_other_invoice_was_registered(self, client: httpx.AsyncClient, world: World) -> None:
    unpaid, item = self._reference(world)
    world.loads(unpaid, item)
    token = await world.token(client)
    # Another invoice with the same reference was registered since.
    world.loads({**unpaid, "reference_to_acknowledge": True}, item)
    res = await world.post(client, {"preview_token": token})
    assert (res.status_code, res.json()["error"]["code"]) == (409, "PREVIEW_STALE")
    preview = res.json()["error"]["details"]["preview"]
    assert {k: preview[k] for k in ("ask", "reason")} == {"ask": "editor", "reason": "payment_reference_reused"}
    assert world["convert"].calls == []


@PLAN
class TestBookingPlanBehaviour:
  async def test_returns_404_and_409_as_the_books_say(self, client: httpx.AsyncClient, world: World) -> None:
    world["read"].result = {"ok": False, "code": "INBOX_ITEM_NOT_FOUND"}
    assert (await world.plan(client)).status_code == 404
    world["read"].result = {"ok": False, "code": "INBOX_ITEM_ALREADY_BOOKED", "details": {"inbox_item_id": ITEM_ID}}
    assert (await world.plan(client)).status_code == 409

  async def test_answers_the_plan_and_a_token_that_pins_it(self, client: httpx.AsyncClient, world: World) -> None:
    first = await world.plan(client)
    assert first.status_code == 200
    data = first.json()["data"]
    assert {k: data["plan"][k] for k in ("form", "ask")} == {"form": "direct", "ask": None}
    assert data["preview_token"].startswith("pv1.")
    # The same books plan the same: the token is deterministic.
    assert await world.token(client) == data["preview_token"]
    # Another answer is another plan.
    assert await world.token(client, "?seller_country=eu") != data["preview_token"]


# ── POST /inkorg/items/{id}/register-and-settle ──────────────────────────────────────────────────────────────────

INVOICE_BODY = {
  "supplier_id": SUPPLIER_ID,
  "supplier_invoice_number": "F-1001",
  "invoice_date": "2026-10-01",
  "due_date": "2026-10-31",
  "payment_reference": "1234567897",
  "items": [{"description": "Konsulttjänst", "amount": 1000, "account_number": "6550", "vat_rate": 0.25}],
}


class Settlement:
  """register-and-settle/__tests__/route.test.ts's beforeEach: the item proposed onto a bank row of 1 250 kr out, the
  convert registering the invoice and the match door settling it."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch, tenant: Seeded, item_id: UUID, tx_id: UUID, invoice_id: UUID) -> None:
    self.item_id, self.tx_id, self.invoice_id = str(item_id), str(tx_id), str(invoice_id)
    self.mocks = Mocks(monkeypatch, "convert", "bank_settle", "read_proposal")
    self.proposal = {
      "transaction_id": self.tx_id,
      "date": "2026-10-03",
      "amount": -1250,
      "currency": "SEK",
      "counterparty": "Leverantören AB",
      "basis": "rule_ocr_reference",
      "evidence_level": "exakt",
    }
    self.registered = {
      "ok": True,
      "created": True,
      "data": {"invoice": {"id": self.invoice_id, "arrival_number": 17}, "items": [], "registration_journal_entry_id": "je-reg", "inbox_item_id": self.item_id},
    }
    self["read_proposal"].result = self.proposal
    self["convert"].result = self.registered
    self["bank_settle"].result = {
      "ok": True,
      "journal_entry_id": "je-pay",
      "plan": {"new_status": "paid", "new_paid_amount": 1250, "new_remaining": 0},
      "settled_invoice": {
        "id": self.invoice_id,
        "status": "paid",
        "registration_journal_entry_id": "je-reg",
        "total": 1250,
        "remaining_amount": 0,
        "currency": "SEK",
      },
      "paid_at": "2026-10-03",
    }

  def __getitem__(self, name: str) -> Fake:
    return self.mocks[name]

  def registering_without_verifikat(self) -> None:
    self["convert"].result = {**self.registered, "data": {**self.registered["data"], "registration_journal_entry_id": None}}

  async def post(self, client: httpx.AsyncClient, body: dict[str, Any] | None = None, item_id: str | None = None) -> httpx.Response:
    return await client.post(
      f"/inkorg/items/{item_id or self.item_id}/register-and-settle", json=body or {"transaction_id": self.tx_id, "invoice": INVOICE_BODY}
    )


async def insert_proposed_item(session: AsyncSession, tenant: Seeded, tx_id: UUID, **columns: Any) -> UUID:
  values = {
    "company_id": tenant.company_id,
    "user_id": tenant.user_id,
    "status": "received",
    "source": "upload",
    "extracted_data": json.dumps({"documentKind": "supplier_invoice"}),
    "bank_match_transaction_id": tx_id,
    "bank_match_basis": "rule_ocr_reference",
    "bank_match_evidence_level": "exakt",
    "bank_match_source_key": "v1:abc",
    **columns,
  }
  names = ", ".join(values)
  placeholders = ", ".join(f"CAST(:{k} AS jsonb)" if k == "extracted_data" else f":{k}" for k in values)
  return (await session.execute(text(f"INSERT INTO invoice_inbox_items ({names}) VALUES ({placeholders}) RETURNING id"), values)).scalar_one()


async def settlement_world(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, tenant: Seeded, *, amount: int = -1250, **item: Any) -> Settlement:
  tx_id = await insert_transaction(session, tenant.company_id, tenant.user_id, amount=amount, description="LEVERANTOREN AB")
  invoice_id = await insert_supplier_invoice(session, tenant.company_id, tenant.user_id, total=1250, remaining_amount=1250)
  item_id = await insert_proposed_item(session, tenant, tx_id, **item)
  return Settlement(monkeypatch, tenant, item_id, tx_id, invoice_id)


@SETTLE
class TestRegisterAndSettleBehaviour:
  async def test_returns_404_for_an_item_of_another_company_or_none_at_all(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    world = await settlement_world(monkeypatch, session, tenant)
    res = await world.post(client, item_id=str(uuid4()))
    assert (res.status_code, res.json()["error"]["code"]) == (404, "INBOX_ITEM_NOT_FOUND")
    assert world["convert"].calls == []

  async def test_refuses_an_item_that_is_already_a_supplier_invoice(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    old = await insert_supplier_invoice(session, tenant.company_id, tenant.user_id)
    world = await settlement_world(monkeypatch, session, tenant, created_supplier_invoice_id=old)
    res = await world.post(client)
    assert (res.status_code, res.json()["error"]["code"]) == (409, "INBOX_ITEM_ALREADY_CONVERTED")
    assert world["convert"].calls == []

  async def test_writes_nothing_when_the_proposal_no_longer_stands_or_names_another_bank_row(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    world = await settlement_world(monkeypatch, session, tenant)
    world["read_proposal"].result = None
    gone = await world.post(client)
    assert (gone.status_code, gone.json()["error"]["code"]) == (409, "INBOX_BANK_MATCH_STALE")
    world["read_proposal"].result = {**world.proposal, "transaction_id": OTHER_TX_ID}
    assert (await world.post(client)).status_code == 409
    assert (world["convert"].calls, world["bank_settle"].calls) == ([], [])

  async def test_writes_nothing_for_a_bank_row_that_is_not_money_out(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    world = await settlement_world(monkeypatch, session, tenant, amount=1250)
    res = await world.post(client)
    assert (res.status_code, res.json()["error"]["code"]) == (400, "MATCH_SI_NOT_EXPENSE")
    assert world["convert"].calls == []

  async def test_answers_the_registration_refusal_and_settles_nothing_when_the_invoice_cannot_be_registered(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    world = await settlement_world(monkeypatch, session, tenant)
    world["convert"].result = {"ok": False, "code": "SUPPLIER_NOT_FOUND"}
    res = await world.post(client)
    assert (res.status_code, res.json()["error"]["code"]) == (404, "SUPPLIER_NOT_FOUND")
    assert world["bank_settle"].calls == []

  async def test_registers_the_invoice_and_settles_it_against_the_proposed_row_faktureringsmetoden(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    world = await settlement_world(monkeypatch, session, tenant)
    res = await world.post(client)
    assert res.status_code == 200
    assert res.json()["data"] == {
      "supplier_invoice_id": world.invoice_id,
      "arrival_number": 17,
      "registration_journal_entry_id": "je-reg",
      "settled": True,
      "invoice_status": "paid",
      "payment_journal_entry_id": "je-pay",
      "settlement_error": None,
    }
    # The convert door's own service, with the body as the person confirmed it.
    ctx, item_id, invoice = world["convert"].calls[0][:3]
    assert (str(ctx.company_id), str(ctx.user_id), item_id) == (str(tenant.company_id), str(tenant.user_id), world.item_id)
    assert (invoice["supplier_invoice_number"], invoice["payment_reference"]) == ("F-1001", "1234567897")
    # The match door's own service: the bank row, the new invoice, and why they are linked.
    settled = world["bank_settle"].calls[0][1]
    assert (str(settled["transaction"]["id"]), str(settled["invoice"]["id"])) == (world.tx_id, world.invoice_id)
    assert (str(settled["user_id"]), str(settled["company_id"])) == (str(tenant.user_id), str(tenant.company_id))
    assert {k: settled["match"][k] for k in ("action", "method")} == {"action": "matched", "method": "inbox_bank_match"}
    assert settled["link_basis"] == {"basis": "user_confirmed", "evidence": {"rule_id": "inbox_bank_match:rule_ocr_reference"}}

  async def test_settles_a_kontantmetoden_invoice_which_has_no_registration_verifikat_against_the_row(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    world = await settlement_world(monkeypatch, session, tenant)
    world.registering_without_verifikat()
    res = await world.post(client)
    assert res.status_code == 200
    assert (res.json()["data"]["settled"], res.json()["data"]["registration_journal_entry_id"]) == (True, None)
    assert len(world["bank_settle"].calls) == 1

  async def test_keeps_the_invoice_registered_and_unpaid_when_settling_fails_and_says_why(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    world = await settlement_world(monkeypatch, session, tenant)
    world["bank_settle"].result = {"ok": False, "code": "INVOICE_PAID_NO_FISCAL_PERIOD", "details": {"paymentDate": "2026-10-03"}}
    res = await world.post(client)
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["supplier_invoice_id"], data["settled"], data["invoice_status"]) == (world.invoice_id, False, "registered")
    assert data["settlement_error"]["code"] == "INVOICE_PAID_NO_FISCAL_PERIOD"
    assert data["settlement_error"]["message"]
    # Nothing undoes the registration.
    assert await row(session, "SELECT id FROM supplier_invoices WHERE id = :id", id=world.invoice_id) is not None

  async def test_settles_a_deferring_companys_invoice_too_the_settlement_books_its_registration_first_then_the_payment(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    world = await settlement_world(monkeypatch, session, tenant)
    # defer_invoice_booking: the convert door registers without a verifikat.
    world.registering_without_verifikat()
    world["bank_settle"].result = {
      **world["bank_settle"].result,
      "settled_invoice": {**world["bank_settle"].result["settled_invoice"], "registration_journal_entry_id": "je-reg-first"},
      "registration_journal_entry_id": "je-reg-first",
    }
    res = await world.post(client)
    assert res.status_code == 200
    assert res.json()["data"] == {
      "supplier_invoice_id": world.invoice_id,
      "arrival_number": 17,
      # The registration verifikat the settlement booked first: the cost once, on 2440.
      "registration_journal_entry_id": "je-reg-first",
      "settled": True,
      "invoice_status": "paid",
      "payment_journal_entry_id": "je-pay",
      "settlement_error": None,
    }
    # No refusal ahead of the settlement: the match door's own service decides, registration first.
    assert len(world["bank_settle"].calls) == 1
    settled = world["bank_settle"].calls[0][1]
    assert (str(settled["invoice"]["id"]), settled["invoice"]["registration_journal_entry_id"]) == (world.invoice_id, None)

  async def test_keeps_a_deferring_companys_invoice_registered_and_unpaid_when_the_bokfor_step_refuses_and_says_why(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    world = await settlement_world(monkeypatch, session, tenant)
    world.registering_without_verifikat()
    world["bank_settle"].result = {"ok": False, "code": "INVOICE_PAID_NO_FISCAL_PERIOD", "details": {"paymentDate": "2026-10-03"}}
    res = await world.post(client)
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["settled"], data["registration_journal_entry_id"], data["invoice_status"]) == (False, None, "registered")
    assert data["settlement_error"]["code"] == "INVOICE_PAID_NO_FISCAL_PERIOD"
