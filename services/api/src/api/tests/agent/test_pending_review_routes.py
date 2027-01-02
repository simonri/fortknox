"""The review of one proposal (agent.api.15): ports of src/app/api/pending-operations/[id]/{items,verifikat}/__tests__/route.test.ts over real
rows, and of src/lib/pending-operations/__tests__/approval-verifikat.test.ts."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
import pytest_asyncio
from api.agent import pending_review_endpoints
from api.agent.pending import approval_verifikat as module
from api.agent.pending.approval_verifikat import approval_verifikat, verifikat_built_at_approval
from api.agent.pending_operation_items import BatchItemsRefused
from api.bookkeeping.service import AccountsNotInChartError
from api.common.structured_errors import get_error_entry
from api.operations.types import OperationContext, OperationOutcome
from api.tests.agent.conftest import Calls, insert_row, pending_operation, scalars, second_company, set_role
from api.tests.fixtures.pg import Seeded, step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

MISSING = "0b0b0b0b-0b0b-4b0b-8b0b-0b0b0b0b0b0b"
A = "11111111-1111-4111-8111-1111111111aa"
B = "11111111-1111-4111-8111-1111111111bb"
EXCLUDED = "11111111-1111-4111-8111-1111111111ff"


@pytest_asyncio.fixture(autouse=True)
async def _company(tenant: Seeded) -> None: ...


def code(response: httpx.Response) -> str:
  return response.json()["error"]["code"]


def collections_batch() -> dict[str, Any]:
  def item(invoice_id: str) -> dict[str, Any]:
    return {
      "kind": "open",
      "invoice_id": invoice_id,
      "case_id": None,
      "invoice_number": "F-1",
      "customer_name": "Kund AB",
      "due_date": "2026-09-01",
      "remaining_amount": 1250,
      "start_step": "reminder",
      "decision_kind": None,
      "reminder_fee_agreed": False,
      "bank_check": "pass",
    }

  excluded = {"kind": "open", "invoice_id": EXCLUDED, "invoice_number": "F-9", "customer_name": "Annan AB", "due_date": "2026-09-02"}
  return {
    "batch_date": "2026-10-07",
    "connection_id": "11111111-1111-4111-8111-1111111111ee",
    "items": [item(A), item(B)],
    "excluded": [{**excluded, "reason": "bank_stale", "block": None}],
  }


def reminder_batch() -> dict[str, Any]:
  def item(invoice_id: str) -> dict[str, Any]:
    return {
      "kind": "reminder",
      "invoice_id": invoice_id,
      "invoice_number": "F-1",
      "customer_name": "Kund AB",
      "recipient": "kund@example.se",
      "due_date": "2026-12-02",
      "level": 1,
      "remaining_amount": 1250,
      "currency": "SEK",
      "bank": "fresh",
    }

  excluded = {"invoice_id": EXCLUDED, "invoice_number": "F-9", "customer_name": "Annan AB", "due_date": "2026-12-01", "reason": "response"}
  return {"batch_date": "2026-12-17", "items": [item(A), item(B)], "excluded": [excluded]}


async def batch(session: AsyncSession, tenant: Seeded, operation_type: str = "collections_daily_batch", **over: Any) -> str:
  params = collections_batch() if operation_type == "collections_daily_batch" else reminder_batch()
  values = {"operation_type": operation_type, "params": params, "actor_type": "cron", "created_at": datetime(2026, 10, 7, 6, 15, tzinfo=UTC), **over}
  return await pending_operation(session, tenant, None, **values)


async def taken_out(session: AsyncSession, tenant: Seeded, operation_id: str, invoice_id: str, kind: str) -> None:
  await insert_row(
    session,
    "collection_batch_removals",
    company_id=tenant.company_id,
    pending_operation_id=operation_id,
    invoice_id=invoice_id,
    kind=kind,
    removed_by=tenant.user_id,
    removed_at=datetime(2026, 10, 7, 7, tzinfo=UTC),
  )


def ids(rows: list[dict[str, Any]]) -> list[str]:
  return [row["invoice_id"] for row in rows]


@pytest.mark.parametrize(("method", "path"), [("GET", "items"), ("PATCH", "items"), ("GET", "verifikat")])
async def test_401_when_not_authenticated(anonymous: httpx.AsyncClient, method: str, path: str) -> None:
  body = {"remove_invoice_ids": [A]} if method == "PATCH" else None
  assert (await anonymous.request(method, f"/pending-operations/{MISSING}/{path}", json=body)).status_code == 401


class TestReadItems:
  async def test_400_for_an_id_that_is_not_a_uuid(self, client: httpx.AsyncClient) -> None:
    assert (await client.get("/pending-operations/nope/items")).status_code == 400

  async def test_404_for_another_operation_type_another_company_or_none(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    invoice = await pending_operation(session, tenant, None, operation_type="create_invoice")
    others = await batch(session, tenant, company_id=await second_company(session, tenant))
    for operation_id in (invoice, others, MISSING):
      response = await client.get(f"/pending-operations/{operation_id}/items")
      assert (response.status_code, code(response)) == (404, "COLLECTION_BATCH_NOT_FOUND")

  async def test_400_for_a_batch_that_cannot_be_read(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    operation_id = await batch(session, tenant, params={"items": []})
    response = await client.get(f"/pending-operations/{operation_id}/items")
    assert (response.status_code, code(response)) == (400, "VALIDATION_ERROR")

  async def test_shows_the_staged_items_less_the_removed_ones_the_excluded_and_the_removals(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded
  ) -> None:
    operation_id, staged = await batch(session, tenant), collections_batch()
    await taken_out(session, tenant, operation_id, B, "open")
    response = await client.get(f"/pending-operations/{operation_id}/items")
    assert response.status_code == 200
    view = response.json()["data"]
    assert {**view, "removed": None, "created_at": None} == {
      "id": operation_id,
      "status": "pending",
      "created_at": None,
      "batch_date": "2026-10-07",
      "items": [staged["items"][0]],
      "excluded": staged["excluded"],
      "removed": None,
    }
    assert [(removal["invoice_id"], removal["kind"], removal["removed_by"]) for removal in view["removed"]] == [(B, "open", str(tenant.user_id))]


class TestNarrowItems:
  async def patch(self, client: httpx.AsyncClient, operation_id: str, *invoice_ids: str) -> httpx.Response:
    return await client.patch(f"/pending-operations/{operation_id}/items", json={"remove_invoice_ids": list(invoice_ids)})

  async def test_403_for_a_member_who_is_not_an_owner_or_administrator(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    operation_id = await batch(session, tenant)
    await set_role(session, tenant, "member")
    assert (await self.patch(client, operation_id, A)).status_code == 403

  async def test_400_for_a_body_without_ids(self, client: httpx.AsyncClient) -> None:
    assert (await self.patch(client, MISSING)).status_code == 400
    assert (await client.patch(f"/pending-operations/{MISSING}/items", json={"add_invoice_ids": [A]})).status_code == 400

  async def test_404_for_something_that_is_not_a_batch_of_this_company(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    others = await batch(session, tenant, company_id=await second_company(session, tenant))
    for operation_id in (MISSING, others):
      assert (await self.patch(client, operation_id, A)).status_code == 404
    assert await scalars(session, "SELECT 1 FROM collection_batch_removals") == []

  async def test_409_for_a_batch_already_decided(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    operation_id = await batch(session, tenant)
    await step(session, text("UPDATE pending_operations SET status = 'rejected' WHERE id = CAST(:id AS uuid)"), {"id": operation_id})
    response = await self.patch(client, operation_id, A)
    assert (response.status_code, code(response)) == (409, "COLLECTION_BATCH_NOT_PENDING")

  async def test_400_for_taking_out_the_last_items_and_nothing_is_taken_out(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    operation_id = await batch(session, tenant)
    response = await self.patch(client, operation_id, A, B)
    assert (response.status_code, code(response)) == (400, "COLLECTION_BATCH_EMPTY")
    assert await scalars(session, "SELECT 1 FROM collection_batch_removals") == []

  async def test_answers_the_service_refusing_the_caller(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """The route's own gates answer these first; the service asks again."""
    collections, reminders = await batch(session, tenant), await batch(session, tenant, "reminder_daily_batch")
    for operation_id, refusal, answered in (
      (collections, "COLLECTION_BATCH_ADMIN_ONLY", (403, "COLLECTION_BATCH_ADMIN_ONLY")),
      (reminders, "COLLECTION_BATCH_NOT_FOUND", (404, "REMINDER_BATCH_NOT_FOUND")),
    ):
      monkeypatch.setattr(pending_review_endpoints, "remove_collection_batch_items", Calls(BatchItemsRefused(refusal, "refused")))
      response = await self.patch(client, operation_id, A)
      assert (response.status_code, code(response)) == answered

  async def test_takes_the_items_out_and_answers_with_the_batch_as_it_now_stands(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded
  ) -> None:
    operation_id = await batch(session, tenant)
    response = await self.patch(client, operation_id, B)
    assert response.status_code == 200
    assert (ids(response.json()["data"]["items"]), ids(response.json()["data"]["removed"])) == ([A], [B])
    # What was staged stays as it was staged.
    assert await scalars(session, "SELECT params FROM pending_operations WHERE id = CAST(:id AS uuid)", id=operation_id) == [collections_batch()]


async def test_a_daily_reminder_batch_shows_its_items_less_the_ones_taken_out_the_excluded_and_which_were_taken_out(
  client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded
) -> None:
  operation_id, staged = await batch(session, tenant, "reminder_daily_batch"), reminder_batch()
  narrowed = await client.patch(f"/pending-operations/{operation_id}/items", json={"remove_invoice_ids": [B]})
  read = await client.get(f"/pending-operations/{operation_id}/items")
  assert (narrowed.status_code, read.status_code) == (200, 200)
  assert narrowed.json() == read.json()
  view = read.json()["data"]
  assert (view["items"], view["excluded"], view["removed_invoice_ids"]) == ([staged["items"][0]], staged["excluded"], [B])
  assert "removed" not in view


STAGED: dict[str, Any] = {
  "inbox_item_id": "item-1",
  "supplier_id": "supplier-1",
  "supplier_invoice_number": "F-1",
  "invoice_date": "2026-05-15",
  "due_date": "2026-06-14",
  "currency": "SEK",
  "exchange_rate": None,
  "vat_treatment": "standard_25",
  "subtotal": 1000,
  "vat_amount": 250,
  "total": 1250,
  "notes": None,
  "items": [{"description": "Rad", "line_total": 1000, "account_number": "6530", "vat_rate": 0.25, "vat_amount": 250}],
}
VERIFIKAT: dict[str, Any] = {
  "entry_date": "2026-05-15",
  "lines": [
    {"account_number": "6530", "debit_amount": 1000, "credit_amount": 0},
    {"account_number": "2641", "debit_amount": 250, "credit_amount": 0},
    {"account_number": "2440", "debit_amount": 0, "credit_amount": 1250},
  ],
  "total_debit": 1250,
  "total_credit": 1250,
}
INBOX = "create_supplier_invoice_from_inbox"


class TestVerifikatRoute:
  ANSWER: dict[str, Any] = {"posts": "verifikat", "verifikat": [VERIFIKAT]}

  @pytest.fixture(autouse=True)
  def answers(self, monkeypatch: pytest.MonkeyPatch) -> Calls:
    fake = Calls(self.ANSWER)
    monkeypatch.setattr(pending_review_endpoints, "approval_verifikat", fake)
    return fake

  async def test_400_for_an_id_that_is_not_a_uuid(self, client: httpx.AsyncClient, answers: Calls) -> None:
    assert (await client.get("/pending-operations/nope/verifikat")).status_code == 400
    assert answers.seen == []

  async def test_404_for_another_companys_proposal(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, answers: Calls) -> None:
    others = await pending_operation(session, tenant, None, operation_type=INBOX, company_id=await second_company(session, tenant))
    response = await client.get(f"/pending-operations/{others}/verifikat")
    assert (response.status_code, code(response)) == (404, "PENDING_OPERATION_NOT_FOUND")
    assert answers.seen == []

  @pytest.mark.parametrize(("operation_type", "params"), [("categorize_transaction", STAGED), (INBOX, {"mode": "register_booked"})])
  async def test_404_for_a_proposal_whose_preview_states_its_rows_or_that_posts_none(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, answers: Calls, operation_type: str, params: dict[str, Any]
  ) -> None:
    operation_id = await pending_operation(session, tenant, None, operation_type=operation_type, params=params)
    assert (await client.get(f"/pending-operations/{operation_id}/verifikat")).status_code == 404
    assert answers.seen == []

  async def test_409_for_a_proposal_that_is_no_longer_pending(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, answers: Calls) -> None:
    operation_id = await pending_operation(session, tenant, None, operation_type=INBOX, status="committed")
    response = await client.get(f"/pending-operations/{operation_id}/verifikat")
    assert (response.status_code, code(response)) == (409, "PENDING_OPERATION_NOT_PENDING")
    assert answers.seen == []

  async def test_answers_what_the_approval_would_post_never_cached(
    self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded, answers: Calls
  ) -> None:
    operation_id = await pending_operation(session, tenant, None, operation_type=INBOX, params=STAGED)
    response = await client.get(f"/pending-operations/{operation_id}/verifikat")
    assert (response.status_code, response.json()) == (200, {"data": self.ANSWER})
    assert response.headers["cache-control"] == "no-store"
    [((ctx, params), _)] = answers.seen
    assert (ctx.company_id, ctx.user_id) == (tenant.company_id, tenant.user_id)
    assert json.loads(json.dumps(params, default=float)) == STAGED


async def test_the_proposals_whose_rows_are_built_at_the_click() -> None:
  assert verifikat_built_at_approval(INBOX, STAGED)
  assert verifikat_built_at_approval(INBOX, None)
  # A registration of an already-booked invoice posts none, and other types state their rows.
  assert not verifikat_built_at_approval(INBOX, {"mode": "register_booked"})
  assert not verifikat_built_at_approval("categorize_transaction", {})
  assert not verifikat_built_at_approval("create_invoice", {})


class TestApprovalVerifikat:
  CTX = cast(OperationContext, SimpleNamespace())

  @pytest.fixture(autouse=True)
  def convert(self, monkeypatch: pytest.MonkeyPatch) -> Calls:
    """The approval's own conversion, which tests/operations/test_inbox_convert_operation.py runs on real rows."""
    fake = Calls(OperationOutcome(ok=True, dry_run=True, preview={"verifikat": VERIFIKAT}))
    monkeypatch.setattr(module, "convert_inbox_item_to_supplier_invoice", fake)
    return fake

  async def refusal(self, convert: Calls, **outcome: Any) -> dict[str, Any]:
    convert.result = OperationOutcome(ok=False, **outcome)
    answer = await approval_verifikat(self.CTX, STAGED)
    assert answer["posts"] == "refused"
    return answer

  async def test_runs_the_approvals_conversion_dry_on_what_was_staged_held_to_the_total_the_approver_saw(self, convert: Calls) -> None:
    assert await approval_verifikat(self.CTX, STAGED) == {"posts": "verifikat", "verifikat": [VERIFIKAT]}
    [((ctx, item, body), options)] = convert.seen
    assert (ctx, item, body.supplier_id, body.supplier_invoice_number) == (self.CTX, "item-1", "supplier-1", "F-1")
    assert [(line.account_number, line.vat_amount) for line in body.items] == [("6530", 250)]
    assert options == {"dry_run": True, "approved_total": 1250, "with_verifikat": True}

  async def test_nothing_now_kontantmetoden_or_deferred_booking(self, convert: Calls) -> None:
    convert.result = OperationOutcome(ok=True, dry_run=True, preview={"verifikat": None})
    assert await approval_verifikat(self.CTX, STAGED) == {"posts": "nothing"}

  async def test_another_currency_without_a_rate_is_known_only_at_the_click_and_riksbanken_is_not_asked(self, convert: Calls) -> None:
    assert await approval_verifikat(self.CTX, {**STAGED, "currency": "EUR", "exchange_rate": None}) == {"posts": "at_approval"}
    assert convert.seen == []
    assert (await approval_verifikat(self.CTX, {**STAGED, "currency": "EUR", "exchange_rate": Decimal("11.43")}))["posts"] == "verifikat"
    [((_, _, body), _)] = convert.seen
    assert (body.currency, float(body.exchange_rate)) == ("EUR", 11.43)

  async def test_a_refusal_in_both_languages_as_the_registry_says_it(self, convert: Calls) -> None:
    entry = get_error_entry("SI_CREATE_NO_FISCAL_PERIOD")
    assert entry is not None
    assert await self.refusal(convert, code="SI_CREATE_NO_FISCAL_PERIOD", details={"invoiceDate": "2026-05-15"}) == {
      "posts": "refused",
      "code": "SI_CREATE_NO_FISCAL_PERIOD",
      "message_sv": entry.message_sv,
      "message_en": entry.message_en,
    }

  async def test_a_refusal_that_names_its_own_numbers_keeps_them_in_swedish(self, convert: Calls) -> None:
    said = "Raderna går inte ihop. Raderna inklusive moms: 1250, totalbelopp: 1350."
    entry = get_error_entry("SI_CREATE_TOTALS_MISMATCH")
    assert entry is not None
    answer = await self.refusal(convert, code="SI_CREATE_TOTALS_MISMATCH", details={"gap": 100}, message_sv=said)
    assert (answer["code"], answer["message_sv"], answer["message_en"]) == ("SI_CREATE_TOTALS_MISMATCH", said, entry.message_en)

  async def test_an_account_the_engine_refuses_its_own_code_naming_the_account(self, convert: Calls) -> None:
    answer = await self.refusal(convert, code="SI_CREATE_FAILED", error=AccountsNotInChartError(["6530"]))
    assert answer["code"] == "ACCOUNTS_NOT_IN_CHART"
    assert "6530" in answer["message_sv"]

  async def test_a_staged_conversion_that_cannot_run_is_refused_before_anything_is_read(self, convert: Calls) -> None:
    no_account = await approval_verifikat(self.CTX, {**STAGED, "items": [{"description": "Rad", "line_total": 1000}]})
    no_number = await approval_verifikat(self.CTX, {**STAGED, "supplier_invoice_number": ""})
    assert [(answer["posts"], answer["code"]) for answer in (no_account, no_number)] == [
      ("refused", "SI_CREATE_ITEM_ACCOUNT_MISSING"),
      ("refused", "SI_CREATE_INVALID_INPUT"),
    ]
    assert convert.seen == []
