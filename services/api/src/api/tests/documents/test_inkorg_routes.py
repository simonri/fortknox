"""Ports of the tests of the Inkorg routes (src/app/api/inkorg/**/route.ts, documents.api.04).

Where the TS mocked the operation behind a route, a case answers it itself through the module the route calls it by:
expectations (the three reads, the planners run for real), companion, remove, removed, restore. The book,
booking-plan and register-and-settle tests mocked the internals of agent's inkorg-book.ts and
inbox-register-and-settle.ts instead: their route-level cases run here, the rest are those operations' own tests and
port with them (agent.api.21, agent.api.20). The portal tests drove portal-service (documents.api.07, a stub) through
the queued Supabase mock: they read the migrated database here, the cases past validation waiting for it (needs_stub).
"""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.agent import service as operations
from api.common.api_schemas import purchasing as purchasing_schemas
from api.documents import expectations_read, inbox_item_actions, inkorg_endpoints
from api.documents.remove_items import MAX_INBOX_ITEMS_PER_REMOVAL
from api.parties import vendor_logos
from api.tests.documents.conftest import anonymous, fake_while_stubbed, make_viewer, row, seed
from api.tests.fixtures.pg import Seeded, insert_transaction
from api.tests.purchasing.purchasing_fakes import default_vat_rate_for_treatment, treatment_deducts_input_vat
from api.transactions import purchases_without_underlag
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ITEM_ID = "6f1c2a40-0000-4000-8000-0000000000a1"
RECEIPT_ID = "6f1c2a40-0000-4000-8000-0000000000a2"
TX_ID = "6f1c2a40-0000-4000-8000-0000000000b2"
DOC_ID = "6f1c2a40-0000-4000-8000-0000000000d1"
TOKEN = "pv1." + "a" * 43


class Recorder:
  """An operation as the TS mocked it: records its calls and answers `result` (or raises `error`)."""

  def __init__(self, result: Any = None) -> None:
    self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    self.result = result
    self.error: Exception | None = None

  async def __call__(self, *args: Any, **kwargs: Any) -> Any:
    self.calls.append((args, kwargs))
    if self.error is not None:
      raise self.error
    return self.result


def patched(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, result: Any = None) -> Recorder:
  recorder = Recorder(result)
  monkeypatch.setattr(module, name, recorder)
  return recorder


def of_tenant(ctx: Any, tenant: Seeded) -> bool:
  return (str(ctx.company_id), str(ctx.user_id)) == (str(tenant.company_id), str(tenant.user_id))


# ── GET /inkorg/expectations ─────────────────────────────────────────────────────────────────────────────────────


def subscription(**overrides: Any) -> dict[str, Any]:
  """A monthly subscription whose receipts come to the intake address the day after the bank row."""
  return {
    "key": "bank:molntjansten",
    "kind": "bank",
    "name": "MOLNTJANSTEN",
    "supplier_id": None,
    "bank_keys": ["molntjansten"],
    "fit": {"cadence": "monthly", "months": 1, "days": 30.44, "window_days": 3, "weak": False},
    "occurrences": [],
    "events": 6,
    "last_seen": "2026-10-15",
    "next": {"expected": "2026-11-15", "from": "2026-11-12", "to": "2026-11-18"},
    "amount": {"usual": 699, "min": 699, "max": 699},
    "door": "intake_email",
    "portal": None,
    "wait_days": 3,
    **overrides,
  }


OPEN = {
  "id": "tx-open",
  "company_id": "company-1",
  "date": "2026-10-15",
  "description": "MOLNTJANSTEN",
  "merchant_name": None,
  "amount": -699,
  "currency": "SEK",
  "amount_sek": -699,
  "exchange_rate": None,
  "journal_entry_id": None,
}


class Reads:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inkorg_endpoints, "today_iso_stockholm", lambda: "2026-10-16")
    self.load = patched(monkeypatch, expectations_read, "load_expectations", [])
    self.open = patched(monkeypatch, purchases_without_underlag, "fetch_purchases_without_underlag", [])
    self.logos = patched(monkeypatch, vendor_logos, "vendor_logo_urls", {})


class TestExpectations:
  async def test_returns_401_when_not_signed_in_and_reads_nothing(self, app: FastAPI, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    reads = Reads(monkeypatch)
    assert (await anonymous(app, "GET", "/inkorg/expectations")).status_code == 401
    assert (reads.load.calls, reads.open.calls) == ([], [])

  async def test_answers_the_expectations_due_within_45_days_and_the_purchases_on_their_way(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reads = Reads(monkeypatch)
    yearly = subscription(
      key="bank:domanregistret",
      name="DOMANREGISTRET",
      bank_keys=["domanregistret"],
      fit={"cadence": "yearly", "months": 12, "days": 365.25, "window_days": 3, "weak": True},
      next={"expected": "2027-09-30", "from": "2027-09-27", "to": "2027-10-03"},
    )
    reads.load.result = [subscription(), yearly]
    reads.open.result = [OPEN, {**OPEN, "id": "tx-other", "description": "BYGGHANDELN"}]
    res = await client.get("/inkorg/expectations")
    assert res.status_code == 200
    (_, company_id, today), _ = reads.load.calls[0]
    assert (str(company_id), today) == (str(tenant.company_id), "2026-10-16")
    assert str(reads.open.calls[0][0][1]) == str(tenant.company_id)
    assert res.json()["data"] == {
      "horizon_days": 45,
      "expectations": [
        {
          "key": "bank:molntjansten",
          "counterparty": "MOLNTJANSTEN",
          "supplier_id": None,
          "cadence": "monthly",
          "expected_on": "2026-11-15",
          "window_from": "2026-11-12",
          "window_to": "2026-11-18",
          "amount": {"usual": 699, "min": 699, "max": 699},
          "door": "intake_email",
          "portal": None,
          "last_seen": "2026-10-15",
          "occurrences": 6,
          "logo_url": None,
        }
      ],
      "on_the_way": [
        {
          "transaction_id": "tx-open",
          "expectation_key": "bank:molntjansten",
          "counterparty": "MOLNTJANSTEN",
          "door": "intake_email",
          "expected_by": "2026-10-18",
        }
      ],
    }

  async def test_carries_the_vendors_stored_icon_looked_up_by_the_expectations_counterpart(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reads = Reads(monkeypatch)
    reads.load.result = [subscription()]
    reads.logos.result = {"bank:molntjansten": "https://storage.example/logos/ab12.png"}
    res = await client.get("/inkorg/expectations")
    assert res.status_code == 200
    assert reads.logos.calls[0][0] == ([{"key": "bank:molntjansten", "name": "MOLNTJANSTEN"}],)
    assert res.json()["data"]["expectations"][0]["logo_url"] == "https://storage.example/logos/ab12.png"

  async def test_answers_empty_lists_for_a_company_with_no_regular_suppliers(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reads = Reads(monkeypatch)
    reads.open.result = [OPEN]
    res = await client.get("/inkorg/expectations")
    assert res.status_code == 200
    assert (res.json()["data"]["expectations"], res.json()["data"]["on_the_way"]) == ([], [])

  async def test_answers_the_error_envelope_when_a_read_fails(self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    reads = Reads(monkeypatch)
    reads.load.error = RuntimeError("statement timeout")
    res = await client.get("/inkorg/expectations")
    assert res.status_code == 500
    assert isinstance(res.json()["error"]["code"], str)


# ── POST /inkorg/items/{id}/book, GET /inkorg/items/{id}/booking-plan (route-level cases) ─────────────────────────


class TestBook:
  """The route-level cases of book/__tests__/route.test.ts. Its other 22 cases test bookInkorgItem with its
  collaborators mocked (readOneClickInput, bookInboxItemDirectly, the convert, the pair guard, ...) and port with
  inkorg-book.ts (agent.api.21)."""

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    book = patched(monkeypatch, operations, "book_inkorg_item")
    assert (await anonymous(app, "POST", f"/inkorg/items/{ITEM_ID}/book", json={"preview_token": TOKEN})).status_code == 401
    assert book.calls == []

  async def test_refuses_a_viewer(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    book = patched(monkeypatch, operations, "book_inkorg_item")
    await make_viewer(session, tenant)
    assert (await client.post(f"/inkorg/items/{ITEM_ID}/book", json={"preview_token": TOKEN})).status_code == 403
    assert book.calls == []

  async def test_returns_400_without_a_token_with_a_malformed_one_or_with_an_unknown_answer(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    book = patched(monkeypatch, operations, "book_inkorg_item")
    for body in (
      {},
      {"preview_token": "not-a-token"},
      {"preview_token": TOKEN, "seller_country": "mars"},
      {"preview_token": TOKEN, "purchase_category": "expense.nothing"},
    ):
      assert (await client.post(f"/inkorg/items/{ITEM_ID}/book", json=body)).status_code == 400, body
    assert book.calls == []

  async def test_returns_400_for_an_acknowledged_warning_that_is_not_a_warning_code(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    book = patched(monkeypatch, operations, "book_inkorg_item")
    res = await client.post(f"/inkorg/items/{ITEM_ID}/book", json={"preview_token": TOKEN, "acknowledged_warnings": ["NOT_A_WARNING"]})
    assert res.status_code == 400
    assert book.calls == []

  async def test_plan_returns_401_when_not_authenticated(self, app: FastAPI, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = patched(monkeypatch, operations, "read_inkorg_booking_plan")
    assert (await anonymous(app, "GET", f"/inkorg/items/{ITEM_ID}/booking-plan")).status_code == 401
    assert plan.calls == []

  async def test_plan_returns_400_for_an_answer_that_is_not_one(self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = patched(monkeypatch, operations, "read_inkorg_booking_plan")
    assert (await client.get(f"/inkorg/items/{ITEM_ID}/booking-plan?seller_country=mars")).status_code == 400
    assert plan.calls == []


# ── POST /inkorg/items/{id}/register-and-settle (route-level cases) ─────────────────────────────────────────────

INVOICE_BODY = {
  "supplier_id": "6f1c2a40-0000-4000-8000-0000000000c3",
  "supplier_invoice_number": "F-1001",
  "invoice_date": "2026-10-01",
  "due_date": "2026-10-31",
  "payment_reference": "1234567897",
  "items": [{"description": "Konsulttjänst", "amount": 1000, "account_number": "6550", "vat_rate": 0.25}],
}
SETTLE_BODY = {"transaction_id": TX_ID, "invoice": INVOICE_BODY}


class TestRegisterAndSettle:
  """The route-level cases of register-and-settle/__tests__/route.test.ts. Its other 10 cases test
  registerAndSettleInboxItem with the convert and the settlement mocked and port with inbox-register-and-settle.ts
  (agent.api.20)."""

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    settle = patched(monkeypatch, operations, "register_and_settle_inbox_item")
    assert (await anonymous(app, "POST", f"/inkorg/items/{ITEM_ID}/register-and-settle", json=SETTLE_BODY)).status_code == 401
    assert settle.calls == []

  async def test_refuses_a_viewer(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    settle = patched(monkeypatch, operations, "register_and_settle_inbox_item")
    await make_viewer(session, tenant)
    assert (await client.post(f"/inkorg/items/{ITEM_ID}/register-and-settle", json=SETTLE_BODY)).status_code == 403
    assert settle.calls == []

  async def test_returns_400_without_a_bank_row_without_an_invoice_or_for_a_privately_paid_invoice(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    settle = patched(monkeypatch, operations, "register_and_settle_inbox_item")
    # The invoice body's line rules read vat's treatmentDeductsInputVat and defaultVatRateForTreatment (stubs), imported by
    # name into the schemas: their TS bodies stand in.
    fake_while_stubbed(monkeypatch, purchasing_schemas, "treatment_deducts_input_vat", treatment_deducts_input_vat, None)
    fake_while_stubbed(monkeypatch, purchasing_schemas, "default_vat_rate_for_treatment", default_vat_rate_for_treatment, None)
    for body in (
      {"invoice": INVOICE_BODY},
      {"transaction_id": TX_ID},
      {"transaction_id": "not-a-uuid", "invoice": INVOICE_BODY},
      {"transaction_id": TX_ID, "invoice": {**INVOICE_BODY, "paid_with_private_funds": True}},
    ):
      assert (await client.post(f"/inkorg/items/{ITEM_ID}/register-and-settle", json=body)).status_code == 400, body
    assert settle.calls == []


# ── POST /inkorg/items/{id}/companion ────────────────────────────────────────────────────────────────────────────


class TestCompanion:
  def follow(self, monkeypatch: pytest.MonkeyPatch) -> Recorder:
    return patched(
      monkeypatch,
      operations,
      "follow_invoice_with_receipt",
      {"ok": True, "data": {"status": "completed", "journal_entry_id": "je-pay", "transaction_id": "tx-x"}},
    )

  async def post(self, client: httpx.AsyncClient, body: Any = None, id_: str = ITEM_ID) -> httpx.Response:
    return await client.post(f"/inkorg/items/{id_}/companion", json={"receipt_item_id": RECEIPT_ID} if body is None else body)

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    follow = self.follow(monkeypatch)
    assert (await anonymous(app, "POST", f"/inkorg/items/{ITEM_ID}/companion", json={"receipt_item_id": RECEIPT_ID})).status_code == 401
    assert follow.calls == []

  async def test_refuses_a_viewer(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    follow = self.follow(monkeypatch)
    await make_viewer(session, tenant)
    assert (await self.post(client)).status_code == 403
    assert follow.calls == []

  async def test_returns_400_without_a_receipt_id_or_with_one_that_is_not_a_uuid(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    follow = self.follow(monkeypatch)
    assert (await self.post(client, {})).status_code == 400
    assert (await self.post(client, {"receipt_item_id": "not-a-uuid"})).status_code == 400
    assert follow.calls == []

  async def test_returns_404_when_either_item_is_not_the_companys(self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    self.follow(monkeypatch).result = {"ok": False, "code": "INBOX_ITEM_NOT_FOUND"}
    res = await self.post(client)
    assert (res.status_code, res.json()["error"]["code"]) == (404, "INBOX_ITEM_NOT_FOUND")

  async def test_returns_409_when_the_two_are_not_one_purchase(self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    self.follow(monkeypatch).result = {"ok": False, "code": "INBOX_COMPANION_NOT_PAIRED"}
    res = await self.post(client)
    assert (res.status_code, res.json()["error"]["code"]) == (409, "INBOX_COMPANION_NOT_PAIRED")
    assert "Kvittot" in res.json()["error"]["message"]

  async def test_brings_the_receipt_onto_the_invoices_booking_in_the_active_company_as_the_signed_in_person(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    follow = self.follow(monkeypatch)
    res = await self.post(client)
    assert res.status_code == 200
    assert res.json()["data"] == {"status": "completed", "journal_entry_id": "je-pay", "transaction_id": "tx-x"}
    (_, company_id, user_id, invoice_id, receipt_id), _ = follow.calls[0]
    assert (str(company_id), str(user_id), invoice_id, receipt_id) == (str(tenant.company_id), str(tenant.user_id), ITEM_ID, RECEIPT_ID)

  async def test_answers_what_it_waits_for_when_the_invoice_is_not_booked_yet(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    self.follow(monkeypatch).result = {"ok": True, "data": {"status": "waiting", "reason": "invoice_unpaid"}}
    res = await self.post(client)
    assert (res.status_code, res.json()["data"]) == (200, {"status": "waiting", "reason": "invoice_unpaid"})


# ── POST /inkorg/items/remove ────────────────────────────────────────────────────────────────────────────────────


def item_id(n: int) -> str:
  return f"6f1c2a40-0000-4000-8000-{n:012d}"


class TestRemove:
  def delete(self, monkeypatch: pytest.MonkeyPatch) -> Recorder:
    recorder = Recorder()

    async def all_removed(ctx: Any, ids: list[str]) -> list[dict[str, Any]]:
      recorder.calls.append(((ctx, ids), {}))
      return recorder.result if recorder.result is not None else [{"id": i, "removed": True} for i in ids]

    monkeypatch.setattr(inbox_item_actions, "delete_inbox_items", all_removed)
    return recorder

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    delete = self.delete(monkeypatch)
    assert (await anonymous(app, "POST", "/inkorg/items/remove", json={"inbox_item_ids": [item_id(1)]})).status_code == 401
    assert delete.calls == []

  async def test_refuses_a_viewer(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    delete = self.delete(monkeypatch)
    await make_viewer(session, tenant)
    assert (await client.post("/inkorg/items/remove", json={"inbox_item_ids": [item_id(1)]})).status_code == 403
    assert delete.calls == []

  async def test_returns_400_for_no_list_an_empty_list_an_id_that_is_not_a_uuid_and_more_ids_than_one_request_takes(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    delete = self.delete(monkeypatch)
    too_many = [item_id(n) for n in range(MAX_INBOX_ITEMS_PER_REMOVAL + 1)]
    for body in ({}, {"inbox_item_ids": []}, {"inbox_item_ids": ["not-a-uuid"]}, {"inbox_item_ids": too_many}):
      assert (await client.post("/inkorg/items/remove", json=body)).status_code == 400
    assert delete.calls == []

  async def test_takes_exactly_as_many_ids_as_the_bound(self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    self.delete(monkeypatch)
    res = await client.post("/inkorg/items/remove", json={"inbox_item_ids": [item_id(n) for n in range(MAX_INBOX_ITEMS_PER_REMOVAL)]})
    assert (res.status_code, res.json()["data"]["removed"]) == (200, MAX_INBOX_ITEMS_PER_REMOVAL)

  async def test_removes_in_the_active_company_as_the_signed_in_person(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    delete = self.delete(monkeypatch)
    await client.post("/inkorg/items/remove", json={"inbox_item_ids": [item_id(1), item_id(2)]})
    (ctx, ids), _ = delete.calls[0]
    assert of_tenant(ctx, tenant)
    assert ids == [item_id(1), item_id(2)]

  async def test_answers_200_with_each_items_own_outcome_when_some_are_refused_with_the_single_removals_words(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    self.delete(monkeypatch).result = [
      {"id": item_id(1), "removed": True},
      {"id": item_id(2), "removed": False, "code": "INBOX_ITEM_DELETE_BOOKED"},
      {"id": item_id(3), "removed": False, "code": "INBOX_ITEM_DELETE_CONVERTED"},
      {"id": item_id(4), "removed": False, "code": "INBOX_ITEM_NOT_FOUND"},
      {"id": item_id(5), "removed": False, "code": "UNKNOWN_ERROR"},
    ]
    res = await client.post("/inkorg/items/remove", json={"inbox_item_ids": [item_id(n) for n in range(1, 6)]})
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["removed"], data["refused"]) == (1, 4)
    assert data["results"] == [
      {"id": item_id(1), "removed": True},
      {
        "id": item_id(2),
        "removed": False,
        "code": "INBOX_ITEM_DELETE_BOOKED",
        "message": "Posten är bokförd och kan inte tas bort.",
        "message_en": "The inbox item is booked and cannot be deleted.",
      },
      {
        "id": item_id(3),
        "removed": False,
        "code": "INBOX_ITEM_DELETE_CONVERTED",
        "message": "Posten är kopplad till en leverantörsfaktura och kan inte tas bort.",
        "message_en": "The inbox item is linked to a supplier invoice and cannot be deleted.",
      },
      {"id": item_id(4), "removed": False, "code": "INBOX_ITEM_NOT_FOUND", "message": "Inkorgsposten hittades inte.", "message_en": "Inbox item not found."},
      {"id": item_id(5), "removed": False, "code": "UNKNOWN_ERROR", "message": "Något gick fel. Försök igen.", "message_en": "An unexpected error occurred."},
    ]

  async def test_answers_200_when_every_item_is_refused(self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    self.delete(monkeypatch).result = [{"id": item_id(1), "removed": False, "code": "INBOX_ITEM_NOT_FOUND"}]
    res = await client.post("/inkorg/items/remove", json={"inbox_item_ids": [item_id(1)]})
    assert res.status_code == 200
    assert {k: res.json()["data"][k] for k in ("removed", "refused")} == {"removed": 0, "refused": 1}


# ── GET /inkorg/items/removed, POST /inkorg/items/restore ─────────────────────────────────────────────────────────

REMOVED = {
  "inbox_item_id": ITEM_ID,
  "document_id": DOC_ID,
  "file_name": "faktura.pdf",
  "vendor_name": "Nordisk Kontorsservice AB",
  "amount": 1250,
  "currency": "SEK",
  "email_from": "faktura@example.test",
  "email_subject": "Faktura F-1",
  "removed_at": "2026-11-16T09:12:44.000Z",
  "removed_by": {"actor_type": "user", "user_id": "user-1"},
}


class TestRemoved:
  def list_(self, monkeypatch: pytest.MonkeyPatch) -> Recorder:
    return patched(monkeypatch, operations, "list_removed_inbox_items", {"ok": True, "data": {"removed_items": [REMOVED]}})

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    listed = self.list_(monkeypatch)
    assert (await anonymous(app, "GET", "/inkorg/items/removed")).status_code == 401
    assert listed.calls == []

  async def test_lists_the_deleted_items_of_the_active_company_a_read_any_member_may_make(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    listed = self.list_(monkeypatch)
    await make_viewer(session, tenant)
    res = await client.get("/inkorg/items/removed")
    assert (res.status_code, res.json()["data"]) == (200, {"removed_items": [REMOVED]})
    assert of_tenant(listed.calls[0][0][0], tenant)

  async def test_answers_the_failure_in_the_error_envelope_when_the_list_could_not_be_read(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    self.list_(monkeypatch).result = {"ok": False, "code": "UNKNOWN_ERROR", "error": RuntimeError("boom")}
    res = await client.get("/inkorg/items/removed")
    assert res.status_code == 500
    assert res.json()["error"]["code"]


class TestRestore:
  def restore(self, monkeypatch: pytest.MonkeyPatch) -> Recorder:
    return patched(monkeypatch, operations, "restore_inbox_item", {"ok": True, "data": {"id": ITEM_ID, "document_id": DOC_ID, "restored": True}})

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    restore = self.restore(monkeypatch)
    assert (await anonymous(app, "POST", "/inkorg/items/restore", json={"inbox_item_id": ITEM_ID})).status_code == 401
    assert restore.calls == []

  async def test_refuses_a_viewer_as_the_removal_does(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    restore = self.restore(monkeypatch)
    await make_viewer(session, tenant)
    assert (await client.post("/inkorg/items/restore", json={"inbox_item_id": ITEM_ID})).status_code == 403
    assert restore.calls == []

  async def test_returns_400_without_an_item_id_or_with_one_that_is_not_a_uuid(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    restore = self.restore(monkeypatch)
    assert (await client.post("/inkorg/items/restore", json={})).status_code == 400
    assert (await client.post("/inkorg/items/restore", json={"inbox_item_id": "not-a-uuid"})).status_code == 400
    assert restore.calls == []

  async def test_returns_404_when_the_company_has_no_deleted_item_under_that_id(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    self.restore(monkeypatch).result = {"ok": False, "code": "INBOX_ITEM_RESTORE_NOT_FOUND"}
    res = await client.post("/inkorg/items/restore", json={"inbox_item_id": ITEM_ID})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "INBOX_ITEM_RESTORE_NOT_FOUND")
    assert res.json()["error"]["message"] == "Det finns ingen borttagen post att lägga tillbaka."

  @pytest.mark.parametrize(
    ("code", "details", "message"),
    [
      ("INBOX_ITEM_RESTORE_IN_INBOX", None, "Dokumentet ligger redan i inkorgen."),
      ("INBOX_ITEM_RESTORE_BOOKED", {"journal_entry_id": "je-1"}, "Dokumentet sitter på en verifikation och kan inte läggas tillbaka i inkorgen."),
      (
        "INBOX_ITEM_RESTORE_LINKED",
        {"linked_to": "bank_transaction"},
        "Dokumentet är underlag till en leverantörsfaktura, ett utlägg eller en banktransaktion och kan inte läggas tillbaka i inkorgen.",
      ),
      ("INBOX_ITEM_RESTORE_DUPLICATE", None, "En kopia av samma fil ligger redan i inkorgen eller är redan bokförd. Posten lades inte tillbaka."),
    ],
  )
  async def test_returns_409_with_a_sentence_that_says_why(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch, code: str, details: Any, message: str
  ) -> None:
    self.restore(monkeypatch).result = {"ok": False, "code": code, **({"details": details} if details else {})}
    res = await client.post("/inkorg/items/restore", json={"inbox_item_id": ITEM_ID})
    error = res.json()["error"]
    assert (res.status_code, error["code"], error["message"]) == (409, code, message)
    assert error["message_en"]
    if details:
      assert error["details"] == details

  async def test_puts_the_item_back_in_the_active_company_as_the_signed_in_person(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    restore = self.restore(monkeypatch)
    res = await client.post("/inkorg/items/restore", json={"inbox_item_id": ITEM_ID})
    assert (res.status_code, res.json()["data"]) == (200, {"id": ITEM_ID, "document_id": DOC_ID, "restored": True})
    (ctx, inbox_item_id), _ = restore.calls[0]
    assert of_tenant(ctx, tenant)
    assert inbox_item_id == ITEM_ID


# ── /inkorg/portals ──────────────────────────────────────────────────────────────────────────────────────────────

# portal_service writes through purchasing's URL rule and key fold (receipt-hunt/company-portals.ts) and names a
# supplier by parties' vendor marks: the writes wait on those owners.
NORMALIZE_PORTAL_URL = "api.expenses.receipt_hunt.company_portals.normalize_portal_url"
PORTAL_NAMING = f"{NORMALIZE_PORTAL_URL}, api.expenses.receipt_hunt.company_portals.portal_key_for, api.parties.vendor_marks.vendor_key_for"


async def insert_portal(
  session: AsyncSession, tenant: Seeded, counterparty_key: str = "telia sverige", vendor_name: str = "Telia", url: str = "https://minasidor.telia.se/foretag"
) -> UUID:
  return (
    await session.execute(
      text("INSERT INTO company_portals (company_id, counterparty_key, vendor_name, url) VALUES (:c, :k, :v, :u) RETURNING id"),
      {"c": tenant.company_id, "k": counterparty_key, "v": vendor_name, "u": url},
    )
  ).scalar_one()


async def portal_count(session: AsyncSession, tenant: Seeded) -> int:
  return (await session.execute(text("SELECT count(*) FROM company_portals WHERE company_id = :c"), {"c": tenant.company_id})).scalar_one()


async def purchase(session: AsyncSession, tenant: Seeded, description: str, merchant_name: str | None = None) -> UUID:
  transaction_id = await insert_transaction(session, tenant.company_id, tenant.user_id, description=description)
  if merchant_name is not None:
    await session.execute(text("UPDATE transactions SET merchant_name = :m WHERE id = :id"), {"m": merchant_name, "id": transaction_id})
  return transaction_id


class TestPortals:
  async def test_get_returns_401_when_not_authenticated(self, app: FastAPI, tenant: Seeded) -> None:
    assert (await anonymous(app, "GET", "/inkorg/portals")).status_code == 401

  async def test_lists_the_companys_own_portals_by_name_read_for_the_active_company(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    await insert_portal(session, tenant)
    await insert_portal(session, tenant, "ellevio", "Ellevio", "https://www.ellevio.se/mina-sidor")
    res = await client.get("/inkorg/portals")
    assert res.status_code == 200
    assert [p["vendor_name"] for p in res.json()["data"]] == ["Ellevio", "Telia"]

  async def test_post_returns_401_when_not_authenticated_and_writes_nothing(self, app: FastAPI, tenant: Seeded, session: AsyncSession) -> None:
    assert (await anonymous(app, "POST", "/inkorg/portals", json={"transaction_id": TX_ID, "url": "minasidor.telia.se"})).status_code == 401
    assert await portal_count(session, tenant) == 0

  async def test_post_refuses_a_viewer(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    await make_viewer(session, tenant)
    assert (await client.post("/inkorg/portals", json={"transaction_id": TX_ID, "url": "minasidor.telia.se"})).status_code == 403
    assert await portal_count(session, tenant) == 0

  async def test_post_returns_400_without_a_purchase_with_a_purchase_id_that_is_not_a_uuid_or_without_a_link(
    self, client: httpx.AsyncClient, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The client never names the supplier: a key it sends is not read.
    from api.documents import portal_service

    create = patched(monkeypatch, portal_service, "create_company_portal")
    for body in ({"url": "minasidor.telia.se"}, {"transaction_id": "tx-1", "url": "minasidor.telia.se"}, {"transaction_id": TX_ID, "url": "   "}):
      assert (await client.post("/inkorg/portals", json=body)).status_code == 400, body
    assert create.calls == []

  @pytest.mark.needs_stub(NORMALIZE_PORTAL_URL)
  async def test_post_returns_400_inkorg_portal_url_invalid_for_a_link_the_rule_refuses_before_reading_anything(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    transaction_id = await purchase(session, tenant, "TELIA SVERIGE AB")
    for url in ("javascript:alert(1)", "ftp://minasidor.telia.se", "https://user:pass@minasidor.telia.se", "localhost"):
      res = await client.post("/inkorg/portals", json={"transaction_id": str(transaction_id), "url": url})
      assert (res.status_code, res.json()["error"]["code"]) == (400, "INKORG_PORTAL_URL_INVALID"), url
      assert "Länken" in res.json()["error"]["message"]
    assert await portal_count(session, tenant) == 0

  @pytest.mark.needs_stub(NORMALIZE_PORTAL_URL)
  async def test_post_returns_404_when_the_purchase_is_not_the_companys(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    res = await client.post("/inkorg/portals", json={"transaction_id": TX_ID, "url": "minasidor.telia.se"})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "INKORG_PORTAL_PURCHASE_NOT_FOUND")
    assert await portal_count(session, tenant) == 0

  @pytest.mark.needs_stub(NORMALIZE_PORTAL_URL)
  async def test_post_returns_422_for_salary_tax_and_a_bank_row_that_names_nobody(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    for description in ("Lön Juli Jakob", "Skatt lön Juni BG 0000050501055", "INTERNET BET 4"):
      transaction_id = await purchase(session, tenant, description)
      res = await client.post("/inkorg/portals", json={"transaction_id": str(transaction_id), "url": "minasidor.telia.se"})
      assert (res.status_code, res.json()["error"]["code"]) == (422, "INKORG_PORTAL_NO_SUPPLIER"), description
    assert await portal_count(session, tenant) == 0

  @pytest.mark.needs_stub(PORTAL_NAMING)
  async def test_post_stores_the_portal_under_the_purchases_own_supplier_with_the_link_as_the_rule_leaves_it(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    transaction_id = await purchase(session, tenant, "TELIA SVERIGE AB")
    res = await client.post("/inkorg/portals", json={"transaction_id": str(transaction_id), "url": "minasidor.telia.se/foretag?session=abc"})
    assert res.status_code == 200
    stored = await row(session, "SELECT counterparty_key, vendor_name, url, created_by FROM company_portals WHERE company_id = :c", c=tenant.company_id)
    assert stored == {"counterparty_key": "telia sverige", "vendor_name": "Telia", "url": "https://minasidor.telia.se/foretag", "created_by": tenant.user_id}
    assert {k: res.json()["data"][k] for k in ("counterparty_key", "vendor_name", "url")} == {
      "counterparty_key": "telia sverige",
      "vendor_name": "Telia",
      "url": "https://minasidor.telia.se/foretag",
    }

  @pytest.mark.needs_stub(PORTAL_NAMING)
  async def test_post_names_the_supplier_as_the_inkorg_shows_the_purchase_the_merchant_name_first_without_its_legal_form(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    transaction_id = await purchase(session, tenant, "ELLEVIO AB AUTOGIRO", merchant_name="ELLEVIO AB")
    await client.post("/inkorg/portals", json={"transaction_id": str(transaction_id), "url": "https://www.ellevio.se/mina-sidor"})
    stored = await row(session, "SELECT counterparty_key, vendor_name FROM company_portals WHERE company_id = :c", c=tenant.company_id)
    assert stored == {"counterparty_key": "ellevio", "vendor_name": "Ellevio"}

  @pytest.mark.needs_stub(PORTAL_NAMING)
  async def test_post_changes_the_link_of_a_supplier_that_has_a_portal_already(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    await insert_portal(session, tenant)
    transaction_id = await purchase(session, tenant, "TELIA SVERIGE AB AUTOGIRO")
    res = await client.post("/inkorg/portals", json={"transaction_id": str(transaction_id), "url": "www.telia.se/foretag/mitt-telia"})
    assert (res.status_code, res.json()["data"]["url"]) == (200, "https://www.telia.se/foretag/mitt-telia")
    assert await portal_count(session, tenant) == 1


class TestPortal:
  async def test_patch_returns_401_when_not_authenticated_and_writes_nothing(self, app: FastAPI, tenant: Seeded, session: AsyncSession) -> None:
    portal_id = await insert_portal(session, tenant)
    assert (await anonymous(app, "PATCH", f"/inkorg/portals/{portal_id}", json={"url": "www.telia.se"})).status_code == 401
    assert (await row(session, "SELECT url FROM company_portals WHERE id = :id", id=portal_id)) == {"url": "https://minasidor.telia.se/foretag"}

  async def test_patch_refuses_a_viewer(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    portal_id = await insert_portal(session, tenant)
    await make_viewer(session, tenant)
    assert (await client.patch(f"/inkorg/portals/{portal_id}", json={"url": "www.telia.se"})).status_code == 403
    assert (await row(session, "SELECT url FROM company_portals WHERE id = :id", id=portal_id)) == {"url": "https://minasidor.telia.se/foretag"}

  @pytest.mark.needs_stub(NORMALIZE_PORTAL_URL)
  async def test_patch_returns_400_without_a_link_and_inkorg_portal_url_invalid_for_one_the_rule_refuses(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    portal_id = await insert_portal(session, tenant)
    assert (await client.patch(f"/inkorg/portals/{portal_id}", json={})).status_code == 400
    res = await client.patch(f"/inkorg/portals/{portal_id}", json={"url": "data:text/html,hej"})
    assert (res.status_code, res.json()["error"]["code"]) == (400, "INKORG_PORTAL_URL_INVALID")
    assert (await row(session, "SELECT url FROM company_portals WHERE id = :id", id=portal_id)) == {"url": "https://minasidor.telia.se/foretag"}

  @pytest.mark.needs_stub(NORMALIZE_PORTAL_URL)
  async def test_patch_returns_404_when_the_portal_is_not_the_companys_or_the_id_is_not_one(self, client: httpx.AsyncClient, tenant: Seeded) -> None:
    res = await client.patch(f"/inkorg/portals/{uuid4()}", json={"url": "www.telia.se"})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "INKORG_PORTAL_NOT_FOUND")
    assert (await client.patch("/inkorg/portals/not-a-uuid", json={"url": "www.telia.se"})).status_code == 404

  @pytest.mark.needs_stub(NORMALIZE_PORTAL_URL)
  async def test_patch_stores_the_new_link_as_the_rule_leaves_it_for_the_company_only(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    portal_id = await insert_portal(session, tenant)
    res = await client.patch(f"/inkorg/portals/{portal_id}", json={"url": "www.telia.se/foretag/mitt-telia?ref=mail"})
    assert (res.status_code, res.json()["data"]["id"]) == (200, str(portal_id))
    assert (await row(session, "SELECT url FROM company_portals WHERE id = :id", id=portal_id)) == {"url": "https://www.telia.se/foretag/mitt-telia"}

  async def test_delete_returns_401_when_not_authenticated_and_deletes_nothing(self, app: FastAPI, tenant: Seeded, session: AsyncSession) -> None:
    portal_id = await insert_portal(session, tenant)
    assert (await anonymous(app, "DELETE", f"/inkorg/portals/{portal_id}")).status_code == 401
    assert await portal_count(session, tenant) == 1

  async def test_delete_refuses_a_viewer(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    portal_id = await insert_portal(session, tenant)
    await make_viewer(session, tenant)
    assert (await client.delete(f"/inkorg/portals/{portal_id}")).status_code == 403
    assert await portal_count(session, tenant) == 1

  async def test_delete_returns_404_when_the_portal_is_not_the_companys_or_the_id_is_not_one(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    await insert_portal(session, tenant)
    res = await client.delete(f"/inkorg/portals/{uuid4()}")
    assert (res.status_code, res.json()["error"]["code"]) == (404, "INKORG_PORTAL_NOT_FOUND")
    assert (await client.delete("/inkorg/portals/..%2Feverything")).status_code == 404
    assert await portal_count(session, tenant) == 1

  async def test_delete_takes_the_portal_away_for_the_company_only(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    portal_id = await insert_portal(session, tenant)
    res = await client.delete(f"/inkorg/portals/{portal_id}")
    assert (res.status_code, res.json()["data"]) == (200, {"id": str(portal_id)})
    assert await portal_count(session, tenant) == 0

  # RLS and a column grant held these in Accounted (tests/pg/company-portals.pg.test.ts, FOLLOWUPS tenancy.tests.02):
  # another company's portal is not found, and a new link changes the url alone.
  async def test_delete_never_takes_another_companys_portal(self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession) -> None:
    stranger = await seed(session, name="Annat AB", org_number="559000-0001")
    portal_id = await insert_portal(session, stranger)
    res = await client.delete(f"/inkorg/portals/{portal_id}")
    assert (res.status_code, res.json()["error"]["code"]) == (404, "INKORG_PORTAL_NOT_FOUND")
    assert await portal_count(session, stranger) == 1

  @pytest.mark.needs_stub(NORMALIZE_PORTAL_URL)
  async def test_patch_changes_the_url_alone_never_the_supplier_the_author_or_the_company(
    self, client: httpx.AsyncClient, tenant: Seeded, session: AsyncSession
  ) -> None:
    portal_id = await insert_portal(session, tenant)
    await session.execute(text("UPDATE company_portals SET created_by = :u WHERE id = :id"), {"u": tenant.user_id, "id": portal_id})
    body = {"url": "www.telia.se/ny", "counterparty_key": "x", "vendor_name": "X", "created_by": str(uuid4()), "company_id": str(uuid4())}
    res = await client.patch(f"/inkorg/portals/{portal_id}", json=body)
    assert res.status_code == 200
    stored = await row(session, "SELECT company_id, counterparty_key, vendor_name, url, created_by FROM company_portals WHERE id = :id", id=portal_id)
    assert stored == {
      "company_id": tenant.company_id,
      "counterparty_key": "telia sverige",
      "vendor_name": "Telia",
      "url": "https://www.telia.se/ny",
      "created_by": tenant.user_id,
    }
