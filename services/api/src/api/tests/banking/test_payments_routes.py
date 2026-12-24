"""Ports of the bank payment route tests of banking.api.10 part 1:

  payments/__tests__/routes.test.ts                    the cases of the availability, orders, approve, unapprove, cancel and
                                                       resolve routes that need no unported library (part 2 has the signing,
                                                       usage and verification cases)
  payments/__tests__/bankgiro-lookup-routes.test.ts    (8)
  payments/__tests__/signing-links-routes.test.ts      (6)
  payments/__tests__/skattekonto-route.test.ts         (5)
  payments/__tests__/skattekonto-route-source.test.ts  (7)
  payments/allowance-requests/__tests__/route.test.ts  (4)

The order reads run against real rows; the services the TS mocked are faked, and so are the ones that are still stubs."""

import hashlib
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.common.zod import safe_parse
from api.mailer import send_payment_signing_request
from api.mailer import service as email
from api.models.user import User
from api.settings import settings
from api.tests.banking.bank_feed_fakes import AsyncSpy, ctx_ids, install, ok, refused
from api.tests.banking.conftest import insert_cash_account, set_role
from api.tests.banking.payment_order_seed import insert_order, insert_signing
from api.tests.fixtures.payment_orders import create_order, seed_supplier_invoice
from api.tests.fixtures.pg import Seeded
from api.tests.ledger.conftest import anonymous
from api.transactions.payments import (
  bankgiro_lookup,
  initiation_provider,
  order_availability,
  order_lifecycle,
  order_list,
  order_prepare,
  order_prepare_skattekonto,
  order_signing_links,
  usage,
)
from api.transactions.payments.schemas import PrepareSkattekontoSchema, SigningMethodSchema
from fastapi import FastAPI
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ORDER = "11111111-1111-4111-8111-111111111111"
INVOICE = "22222222-2222-4222-8222-222222222222"
ACCOUNT = "33333333-3333-4333-8333-333333333333"
LINK = "22222222-2222-4222-8222-222222222222"
UA = {"x-forwarded-for": "203.0.113.9", "user-agent": "Browser/1.0"}


def code(res: httpx.Response) -> tuple[int, str]:
  return res.status_code, res.json()["error"]["code"]


@pytest.mark.parametrize(
  ("method", "url", "body"),
  [
    ("GET", "/payments/availability", None),
    ("GET", "/payments/orders", None),
    ("POST", "/payments/orders", {}),
    ("POST", "/payments/orders/approve", {}),
    ("POST", "/payments/orders/unapprove", {}),
    ("POST", f"/payments/orders/{ORDER}/cancel", {}),
    ("POST", f"/payments/orders/{ORDER}/resolve", {"resolution": "not_at_bank"}),
    ("POST", "/payments/orders/skattekonto", {"cash_account_id": ACCOUNT}),
    ("POST", "/payments/orders/skattekonto", {"cash_account_id": ACCOUNT, "source": "agi", "year": 2026, "month": 10}),
    ("GET", "/payments/signing-links", None),
    ("POST", "/payments/signing-links", {"order_ids": [ORDER]}),
    ("DELETE", f"/payments/signing-links/{LINK}", None),
    ("GET", "/payments/creditor-lookup?giro=5050-1055&type=bankgiro", None),
    ("GET", "/payments/giro-numbers", None),
    ("POST", "/payments/allowance-requests", {"monthly_payments_wanted": 40}),
  ],
)
async def test_answers_401_without_a_session(app: FastAPI, company: UUID, method: str, url: str, body: Any) -> None:
  assert (await anonymous(app, method, url, **({} if body is None else {"json": body}))).status_code == 401


@pytest.mark.parametrize(
  ("method", "url", "body"),
  [
    ("POST", "/payments/orders", {"supplier_invoice_ids": [INVOICE], "cash_account_id": ACCOUNT}),
    ("POST", "/payments/orders/approve", {"order_ids": [ORDER]}),
    ("POST", "/payments/orders/unapprove", {"order_ids": [ORDER]}),
    ("POST", f"/payments/orders/{ORDER}/cancel", {}),
    ("POST", f"/payments/orders/{ORDER}/resolve", {"resolution": "not_at_bank"}),
    ("POST", "/payments/orders/skattekonto", {"cash_account_id": ACCOUNT}),
    ("POST", "/payments/signing-links", {"order_ids": [ORDER]}),
    ("DELETE", f"/payments/signing-links/{LINK}", None),
    ("POST", "/payments/allowance-requests", {"monthly_payments_wanted": 40}),
  ],
)
async def test_a_viewer_writes_nothing(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, method: str, url: str, body: Any) -> None:
  """requireWrite, which the TS mocked away."""
  await set_role(session, company, user.id, "viewer")
  assert (await client.request(method, url, **({} if body is None else {"json": body}))).status_code == 403


class TestOrderBodies:
  @pytest.fixture(autouse=True)
  def services(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncSpy]:
    names = ("approve_payment_orders", "unapprove_payment_orders", "cancel_payment_order", "resolve_order")
    return install(monkeypatch, order_lifecycle, *names, answer=ok({"ok": "yes"})) | install(
      monkeypatch, order_prepare, "prepare_payment_orders", answer=ok({"orders": []})
    )

  async def test_orders_needs_invoices_and_an_account(self, client: httpx.AsyncClient, company: UUID, services: dict[str, AsyncSpy]) -> None:
    assert (await client.post("/payments/orders", json={"supplier_invoice_ids": []})).status_code == 400
    for date_ in ("2026-02-30", "20 oktober"):
      body = {"supplier_invoice_ids": [INVOICE], "cash_account_id": ACCOUNT, "execution_date": date_}
      assert (await client.post("/payments/orders", json=body)).status_code == 400
    assert services["prepare_payment_orders"].calls == []

  async def test_approve_needs_order_ids(self, client: httpx.AsyncClient, company: UUID, services: dict[str, AsyncSpy]) -> None:
    assert (await client.post("/payments/orders/approve", json={"order_ids": ["not-a-uuid"]})).status_code == 400
    assert services["approve_payment_orders"].calls == []

  async def test_resolve_needs_a_resolution_and_paid_needs_the_payment_row(
    self, client: httpx.AsyncClient, company: UUID, services: dict[str, AsyncSpy]
  ) -> None:
    for body in ({}, {"resolution": "maybe"}, {"resolution": "paid"}, {"resolution": "paid", "supplier_invoice_payment_id": "not-a-uuid"}):
      assert (await client.post(f"/payments/orders/{ORDER}/resolve", json=body)).status_code == 400
    assert services["resolve_order"].calls == []

  async def test_cancel_answers_400_for_a_release_unsigned_that_is_not_a_boolean(
    self, client: httpx.AsyncClient, company: UUID, services: dict[str, AsyncSpy]
  ) -> None:
    assert (await client.post(f"/payments/orders/{ORDER}/cancel", json={"release_unsigned": "yes"})).status_code == 400
    assert services["cancel_payment_order"].calls == []

  async def test_hands_each_body_to_its_service(self, client: httpx.AsyncClient, company: UUID, user: User, services: dict[str, AsyncSpy]) -> None:
    """What the TS saw through the libraries' own writes."""
    signer = {"ipAddress": "203.0.113.9", "userAgent": "Browser/1.0"}
    row = str(uuid4())
    sent = [
      ("approve", {"order_ids": [ORDER]}, "approve_payment_orders", {"orderIds": [ORDER], "confirmedPayeeInvoiceIds": None}),
      (
        "approve",
        {"order_ids": [ORDER], "confirmed_payee_invoice_ids": [INVOICE]},
        "approve_payment_orders",
        {"orderIds": [ORDER], "confirmedPayeeInvoiceIds": [INVOICE]},
      ),
      ("unapprove", {"order_ids": [ORDER]}, "unapprove_payment_orders", {"orderIds": [ORDER]}),
      (f"{ORDER}/cancel", {}, "cancel_payment_order", {"orderId": ORDER, "signer": signer, "releaseUnsigned": False}),
      (f"{ORDER}/cancel", {"release_unsigned": True}, "cancel_payment_order", {"orderId": ORDER, "signer": signer, "releaseUnsigned": True}),
      (
        f"{ORDER}/resolve",
        {"resolution": "not_at_bank"},
        "resolve_order",
        {"orderId": ORDER, "resolution": "not_at_bank", "supplierInvoicePaymentId": None, "signer": signer},
      ),
      (
        f"{ORDER}/resolve",
        {"resolution": "paid", "supplier_invoice_payment_id": row},
        "resolve_order",
        {"orderId": ORDER, "resolution": "paid", "supplierInvoicePaymentId": row, "signer": signer},
      ),
    ]
    for path, body, name, expected in sent:
      res = await client.post(f"/payments/orders/{path}", json=body, headers=UA)
      assert (res.status_code, res.json()) == (200, {"data": {"ok": "yes"}})
      op, input_ = services[name].last
      assert ctx_ids(op) == (company, user.id)
      assert input_ == expected

  async def test_prepares_with_201_and_previews_with_200(self, client: httpx.AsyncClient, company: UUID, services: dict[str, AsyncSpy]) -> None:
    body = {"supplier_invoice_ids": [INVOICE], "cash_account_id": ACCOUNT, "execution_date": "2026-10-20"}
    assert (await client.post("/payments/orders", json=body)).status_code == 201
    input_ = services["prepare_payment_orders"].last[1]
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", input_.pop("today"))
    assert input_ == {"supplierInvoiceIds": [INVOICE], "cashAccountId": ACCOUNT, "executionDate": "2026-10-20", "useStatedPayeeFor": None, "dryRun": False}

    services["prepare_payment_orders"].answer = SimpleNamespace(ok=True, dry_run=True, preview={"lines": []}, data=None)
    res = await client.post("/payments/orders", json={**body, "execution_date": None, "use_stated_payee_for": [INVOICE], "dry_run": True})
    assert (res.status_code, res.json()) == (200, {"data": {"lines": []}})
    input_ = services["prepare_payment_orders"].last[1]
    assert (input_["executionDate"], input_["useStatedPayeeFor"], input_["dryRun"]) == (None, [INVOICE], True)

  @pytest.mark.parametrize(
    ("path", "name", "refusal", "status"),
    [
      ("approve", "approve_payment_orders", "PAYMENT_ORDER_NOT_FOUND", 404),
      ("approve", "approve_payment_orders", "PAYMENT_ORDERS_PAYEE_CONFIRMATION_REQUIRED", 409),
      (f"{ORDER}/cancel", "cancel_payment_order", "PAYMENT_ORDER_NOT_FOUND", 404),
      (f"{ORDER}/cancel", "cancel_payment_order", "PAYMENT_CANCEL_UNSIGNED_REFUSED", 409),
      (f"{ORDER}/cancel", "cancel_payment_order", "PAYMENT_CANCEL_NOT_CONFIRMED", 502),
      (f"{ORDER}/cancel", "cancel_payment_order", "PAYMENT_PROVIDER_UNAVAILABLE", 503),
      (f"{ORDER}/resolve", "resolve_order", "PAYMENT_ORDER_CREATE_IN_PROGRESS", 409),
    ],
  )
  async def test_answers_a_refusal_in_its_envelope(
    self, client: httpx.AsyncClient, company: UUID, services: dict[str, AsyncSpy], path: str, name: str, refusal: str, status: int
  ) -> None:
    services[name].answer = refused(refusal)
    res = await client.post(f"/payments/orders/{path}", json={"order_ids": [ORDER], "resolution": "not_at_bank"})
    assert code(res) == (status, refusal)


async def test_availability_answers_the_readiness_as_it_is(client: httpx.AsyncClient, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
  dark = {
    "available": False,
    "reason": "no_provider",
    "provider": None,
    "accounts": [],
    "signer_known": False,
    "verification": None,
    "readiness": "unavailable",
  }
  readiness = AsyncSpy(dark)
  monkeypatch.setattr(order_availability, "get_payments_readiness", readiness)
  res = await client.get("/payments/availability")
  assert (res.status_code, res.json()) == (200, {"data": dark})
  assert ctx_ids(readiness.last[0]) == (company, user.id)


class TestListOrders:
  @pytest_asyncio.fixture
  async def account(self, session: AsyncSession, company: UUID) -> UUID:
    return await insert_cash_account(session, company, ledger_account="1935")

  async def test_lists_the_company_orders_newest_first_narrowed_by_status(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, account: UUID
  ) -> None:
    older = await insert_order(session, company, user.id, account, day=1)
    newer = await insert_order(session, company, user.id, account, day=2)
    await insert_order(session, company, user.id, account, day=3, status="approved")
    stranger = await seed_supplier_invoice(session)
    await create_order(session, stranger, "737.5")
    res = await client.get("/payments/orders?status=draft,bogus")
    assert res.status_code == 200
    data = res.json()["data"]
    assert [o["id"] for o in data] == [newer, older]
    # Named columns: the unknown outcome is shown, internals are not.
    assert "outcome_unknown_at" in data[0]
    assert not {"idempotency_key", "provider_payment_id", "company_id", "debtor_snapshot"} & set(data[0])
    assert data[0]["supplier_invoice"] is None
    assert [o["status"] for o in (await client.get("/payments/orders?status=bogus")).json()["data"]] == ["approved", "draft", "draft"]

  async def test_reads_the_first_value_of_a_repeated_parameter(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, account: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """URLSearchParams.get, which Starlette's QueryParams.get is not. Not in the TS."""
    await insert_order(session, company, user.id, account, day=1)
    await insert_order(session, company, user.id, account, day=2, status="approved")
    listed = (await client.get("/payments/orders?status=draft&status=approved")).json()["data"]
    assert [o["status"] for o in listed] == ["draft"]
    orders = install(monkeypatch, order_list, "list_payment_orders", answer=[])["list_payment_orders"]
    await client.get(f"/payments/orders?supplier_invoice_id={INVOICE}&supplier_invoice_id={ORDER}&salary_run_id={ACCOUNT}&salary_run_id={ORDER}")
    assert (orders.calls[-1][1]["supplier_invoice_id"], orders.calls[-1][1]["salary_run_id"]) == (INVOICE, ACCOUNT)
    used = install(monkeypatch, usage, "get_bank_payments_usage", answer={})["get_bank_payments_usage"]
    await client.get("/payments/usage?period=2026-09&period=2026-10")
    assert used.last[2] == "2026-09"
    verified = install(monkeypatch, order_availability, "get_company_payment_verification", answer=ok({}))["get_company_payment_verification"]
    await client.get("/payments/verification?refresh=1&refresh=0")
    assert verified.calls[-1][1] == {"refresh": True}

  async def test_brings_what_the_invoices_document_states_and_narrows_by_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, account: UUID
  ) -> None:
    await insert_order(session, company, user.id, account, day=1)
    world = await seed_supplier_invoice(session, seeded=Seeded(company_id=company, user_id=user.id, fiscal_period_id=uuid4()))
    order = await create_order(session, world, "737.5")
    await session.execute(
      text("UPDATE supplier_invoices SET payment_reference = '4400112233', payee_bankgiro = '50501055' WHERE id = :i"), {"i": world.invoice_id}
    )
    document = (
      await session.execute(
        text("""
          INSERT INTO document_attachments (company_id, user_id, storage_path, file_name, mime_type, sha256_hash)
          VALUES (:c, :u, 'x/faktura.pdf', 'faktura.pdf', 'application/pdf', :h) RETURNING id
        """),
        {"c": company, "u": user.id, "h": "a" * 64},
      )
    ).scalar_one()
    await session.execute(text("UPDATE supplier_invoices SET document_id = :d WHERE id = :i"), {"d": document, "i": world.invoice_id})
    [row] = (await client.get(f"/payments/orders?supplier_invoice_id={world.invoice_id}")).json()["data"]
    assert row["id"] == str(order.id)
    invoice = row["supplier_invoice"]
    assert invoice.pop("supplier_invoice_number").startswith("CD-")
    assert invoice == {
      "supplier": {"name": "Derome Bygg AB"},
      "id": str(world.invoice_id),
      "document_id": str(document),
      "payee_bankgiro": "50501055",
      "payee_plusgiro": None,
      "payee_clearing": None,
      "payee_account": None,
      "payee_iban": None,
      "payment_reference": "4400112233",
      "total": 737.5,
      "currency": "SEK",
      "due_date": "2026-10-20",
      "document": {"mime_type": "application/pdf", "file_name": "faktura.pdf"},
    }
    # A filter that is no uuid is dropped, not refused.
    assert len((await client.get("/payments/orders?supplier_invoice_id=nope&salary_run_id=nope")).json()["data"]) == 2
    assert (await client.get(f"/payments/orders?salary_run_id={uuid4()}")).json()["data"] == []

  async def test_marks_an_order_still_awaiting_signature_in_a_finished_signing_as_the_bank_confirming_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, account: UUID
  ) -> None:
    finished, running = await insert_signing(session, company, user.id, "signed"), await insert_signing(session, company, user.id)
    late = await insert_order(session, company, user.id, account, day=3, status="awaiting_signature", signing=finished)
    done = await insert_order(session, company, user.id, account, day=2, status="accepted", signing=finished)
    signing = await insert_order(session, company, user.id, account, day=1, status="awaiting_signature", signing=running)
    data = (await client.get("/payments/orders")).json()["data"]
    assert [(o["id"], o["bank_confirming"]) for o in data] == [(late, True), (done, False), (signing, False)]

  async def test_reads_no_signing_when_no_order_awaits_a_signature(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, account: UUID
  ) -> None:
    done = await insert_signing(session, company, user.id, "signed")
    await insert_order(session, company, user.id, account, day=1)
    await insert_order(session, company, user.id, account, day=2, status="accepted", signing=done)
    connection = (await session.connection()).sync_connection
    assert connection is not None
    statements: list[str] = []

    def record(_c: Any, _cursor: Any, statement: str, *_: Any) -> None:
      statements.append(statement)

    event.listen(connection, "before_cursor_execute", record)
    try:
      data = (await client.get("/payments/orders")).json()["data"]
    finally:
      event.remove(connection, "before_cursor_execute", record)
    assert [(o["bank_confirming"], o["sign_again"], o["sign_second"]) for o in data] == [(False, False, False)] * 2
    assert any("FROM payment_orders" in s for s in statements)
    assert not any("payment_order_batches" in s for s in statements)

  async def test_offers_kontrasignera_where_the_bank_takes_the_second_signature_through_the_api(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, account: UUID
  ) -> None:
    at_seb = await insert_signing(session, company, user.id, "awaiting_second_signer")
    online = await insert_signing(session, company, user.id, "awaiting_second_signer")
    seb = await insert_order(session, company, user.id, account, day=3, status="awaiting_second_signer", signing=at_seb, second_signature_via_api=True)
    other = await insert_order(session, company, user.id, account, day=2, status="awaiting_second_signer", signing=online, second_signature_via_api=False)
    planned = await insert_order(session, company, user.id, account, day=1, status="accepted", signing=online)
    data = (await client.get("/payments/orders")).json()["data"]
    assert [(o["id"], o["sign_second"]) for o in data] == [(seb, True), (other, False), (planned, False)]

  async def test_offers_to_sign_again_a_payment_waiting_unsigned_at_the_bank_after_its_bankid_was_abandoned(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, account: UUID
  ) -> None:
    abandoned, running, stopped = [await insert_signing(session, company, user.id, s) for s in ("created", "awaiting_signature", "failed")]
    ids = [
      await insert_order(session, company, user.id, account, day=5, status="submitted", signing=abandoned),
      await insert_order(session, company, user.id, account, day=4, status="submitted", signing=running, provider_payment_id=None),
      await insert_order(session, company, user.id, account, day=3, status="submitted", signing=abandoned, provider_payment_id=None, outcome_unknown=True),
      await insert_order(session, company, user.id, account, day=2, status="submitted", signing=stopped),
      await insert_order(session, company, user.id, account, day=1, status="awaiting_signature", signing=running),
    ]
    data = (await client.get("/payments/orders")).json()["data"]
    assert [(o["id"], o["sign_again"]) for o in data] == list(zip(ids, (True, False, False, False, False), strict=True))
    assert all("provider_payment_id" not in o for o in data)


class TestCreditorLookup:
  URL = "/payments/creditor-lookup"

  @pytest.fixture(autouse=True)
  def lookup(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncSpy]:
    monkeypatch.setattr(settings, "OPENPAYMENTS_BANKGIRO_LOOKUP", "true")
    spies = install(monkeypatch, bankgiro_lookup, "bankgiro_lookup_open", "lookup_creditor_name", "lookup_company_giro_numbers")
    spies["bankgiro_lookup_open"].answer = True
    return spies

  async def test_is_a_probe_without_a_giro_enabled_true_or_false_nothing_asked(
    self, client: httpx.AsyncClient, company: UUID, lookup: dict[str, AsyncSpy], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    res = await client.get(self.URL)
    assert (res.status_code, res.json()["data"]) == (200, {"enabled": True})
    assert lookup["bankgiro_lookup_open"].last[0].company_id == company
    # Flag on, but no connector key or a sandbox company: the probe says so.
    lookup["bankgiro_lookup_open"].answer = False
    assert (await client.get(self.URL)).json()["data"] == {"enabled": False}
    lookup["bankgiro_lookup_open"].answer = True
    monkeypatch.setattr(settings, "OPENPAYMENTS_BANKGIRO_LOOKUP", "")
    assert (await client.get(self.URL)).json()["data"] == {"enabled": False}
    assert lookup["lookup_creditor_name"].calls == []

  async def test_answers_enabled_false_without_validating_when_the_flag_is_off_even_with_a_broken_query(
    self, client: httpx.AsyncClient, company: UUID, lookup: dict[str, AsyncSpy], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "OPENPAYMENTS_BANKGIRO_LOOKUP", "false")
    res = await client.get(f"{self.URL}?giro=1&type=iban")
    assert (res.status_code, res.json()["data"]) == (200, {"enabled": False})
    assert lookup["lookup_creditor_name"].calls == []

  async def test_refuses_a_giro_without_a_valid_type_or_too_short_with_400(self, client: httpx.AsyncClient, company: UUID, lookup: dict[str, AsyncSpy]) -> None:
    for query in ("giro=5050-1055", "giro=5050-1055&type=iban", "giro=1234&type=bankgiro"):
      assert (await client.get(f"{self.URL}?{query}")).status_code == 400
    assert lookup["lookup_creditor_name"].calls == []

  async def test_answers_the_flattened_lookup_for_a_giro_passing_the_ocr_and_the_invoice_reference(
    self, client: httpx.AsyncClient, company: UUID, user: User, lookup: dict[str, AsyncSpy]
  ) -> None:
    warnings = [{"code": "OCR_REF_INVALID", "text": None}]
    creditor = lookup["lookup_creditor_name"]
    creditor.answer = {"enabled": True, "available": True, "creditorName": "Derome Bygg AB", "ocrValid": False, "warnings": warnings}
    res = await client.get(f"{self.URL}?giro=5050-1055&type=bankgiro&ocr=12")
    assert res.status_code == 200
    assert res.json()["data"] == {
      "enabled": True,
      "available": True,
      "reason": None,
      "creditor_name": "Derome Bygg AB",
      "ocr_valid": False,
      "warnings": warnings,
    }
    op, input_ = creditor.last
    assert ctx_ids(op) == (company, user.id)
    assert input_ == {"giro": "5050-1055", "type": "bankgiro", "ocr": "12", "invoiceRef": None}

    creditor.answer = {"enabled": True, "available": False, "reason": "not_found"}
    data = (await client.get(f"{self.URL}?giro=5050-1055&type=plusgiro&invoice_ref=INV-1")).json()["data"]
    assert (data["enabled"], data["available"], data["reason"], data["creditor_name"]) == (True, False, "not_found", None)
    assert creditor.last[1] == {"giro": "5050-1055", "type": "plusgiro", "ocr": None, "invoiceRef": "INV-1"}

  async def test_answers_the_companys_registered_giro_numbers_flattened(
    self, client: httpx.AsyncClient, company: UUID, user: User, lookup: dict[str, AsyncSpy]
  ) -> None:
    giros = [{"number": "5050-1055", "type": "bankgiro", "name": "Derome Bygg AB"}]
    lookup["lookup_company_giro_numbers"].answer = {"enabled": True, "available": True, "giroNumbers": giros}
    res = await client.get("/payments/giro-numbers")
    assert (res.status_code, res.json()["data"]) == (200, {"enabled": True, "available": True, "reason": None, "giro_numbers": giros})
    assert ctx_ids(lookup["lookup_company_giro_numbers"].last[0]) == (company, user.id)

  async def test_answers_enabled_false_as_a_200_when_the_service_says_so(self, client: httpx.AsyncClient, company: UUID, lookup: dict[str, AsyncSpy]) -> None:
    lookup["lookup_company_giro_numbers"].answer = {"enabled": False}
    res = await client.get("/payments/giro-numbers")
    assert (res.status_code, res.json()["data"]) == (200, {"enabled": False, "available": False, "reason": None, "giro_numbers": []})


class TestSigningLinks:
  @pytest.fixture(autouse=True)
  def service(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncSpy]:
    spies = install(monkeypatch, order_signing_links, "issue_payment_signing_link", "list_open_payment_signing_links", "cancel_payment_signing_link")
    spies["issue_payment_signing_link"].answer = ok(
      {
        "signing_link_id": LINK,
        "url": "https://app.accounted.se/betala/abc",
        "expires_at": "2026-10-17T09:00:00.000Z",
        "email_sent": True,
        "order_count": 1,
        "total_amount": Decimal("737.5"),
        "currency": "SEK",
      }
    )
    spies["list_open_payment_signing_links"].answer = [{"signing_link_id": LINK, "recipient_email": "anna@example.se", "payment_order_ids": [ORDER]}]
    spies["cancel_payment_signing_link"].answer = ok({"signing_link_id": LINK, "cancelled": True})
    return spies

  async def test_validates_the_orders_the_address_and_the_note(self, client: httpx.AsyncClient, company: UUID, service: dict[str, AsyncSpy]) -> None:
    for body in (
      {},
      {"order_ids": []},
      {"order_ids": ["not-a-uuid"]},
      {"order_ids": [ORDER], "recipient_email": "not-an-email"},
      {"order_ids": [ORDER], "note": "x" * 501},
    ):
      assert (await client.post("/payments/signing-links", json=body)).status_code == 400
    assert service["issue_payment_signing_link"].calls == []

  async def test_makes_the_link_as_the_person_signed_in_for_the_active_company_and_answers_the_url(
    self, client: httpx.AsyncClient, company: UUID, user: User, service: dict[str, AsyncSpy]
  ) -> None:
    res = await client.post("/payments/signing-links", json={"order_ids": [ORDER], "recipient_email": "anna@example.se", "note": "Oktober"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["url"], data["email_sent"], data["total_amount"]) == ("https://app.accounted.se/betala/abc", True, 737.5)
    op, input_ = service["issue_payment_signing_link"].last
    assert ctx_ids(op) == (company, user.id)
    assert input_ == {"orderIds": [ORDER], "recipientEmail": "anna@example.se", "note": "Oktober"}

  async def test_answers_a_refusal_of_the_rules_in_its_envelope(self, client: httpx.AsyncClient, company: UUID, service: dict[str, AsyncSpy]) -> None:
    service["issue_payment_signing_link"].answer = refused("PAYMENT_SIGNING_LINK_ALREADY_OPEN")
    assert code(await client.post("/payments/signing-links", json={"order_ids": [ORDER]})) == (409, "PAYMENT_SIGNING_LINK_ALREADY_OPEN")

  async def test_lists_the_open_links_of_the_active_company(self, client: httpx.AsyncClient, company: UUID, service: dict[str, AsyncSpy]) -> None:
    res = await client.get("/payments/signing-links")
    assert res.status_code == 200
    assert len(res.json()["data"]) == 1
    assert service["list_open_payment_signing_links"].last[0].company_id == company

  async def test_answers_404_for_a_malformed_id_without_asking_the_service_and_for_an_unknown_link(
    self, client: httpx.AsyncClient, company: UUID, service: dict[str, AsyncSpy]
  ) -> None:
    assert code(await client.delete("/payments/signing-links/x")) == (404, "PAYMENT_SIGNING_LINK_NOT_FOUND")
    assert service["cancel_payment_signing_link"].calls == []
    service["cancel_payment_signing_link"].answer = refused("PAYMENT_SIGNING_LINK_NOT_FOUND")
    assert (await client.delete(f"/payments/signing-links/{LINK}")).status_code == 404

  async def test_cancels_the_link_as_the_person_signed_in(self, client: httpx.AsyncClient, company: UUID, user: User, service: dict[str, AsyncSpy]) -> None:
    res = await client.delete(f"/payments/signing-links/{LINK}")
    assert res.status_code == 200
    assert res.json()["data"]["cancelled"] is True
    op, input_ = service["cancel_payment_signing_link"].last
    assert ctx_ids(op) == (company, user.id)
    assert input_ == {"signingLinkId": LINK}


class TestSigningLinksRoundTrip:
  """The routes over the ported service itself (its own suite is test_payments_order_signing_links.py)."""

  async def test_a_link_is_made_listed_opened_once_per_payment_and_cancelled(
    self, app: FastAPI, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    mailed = AsyncSpy(True)
    monkeypatch.setattr(send_payment_signing_request, "send_payment_signing_request_mail", mailed)
    account = await insert_cash_account(session, company, ledger_account="1935")
    draft = await insert_order(session, company, user.id, account, day=1)
    order = await insert_order(session, company, user.id, account, day=2, status="approved")

    async def refused_because() -> str:
      res = await client.post("/payments/signing-links", json={"order_ids": [order]})
      assert code(res) == (403, "PAYMENTS_UNAVAILABLE")
      return res.json()["error"]["details"]["reason"]

    provider = AsyncSpy(None)
    monkeypatch.setattr(initiation_provider, "get_payment_initiation_provider", provider)
    assert await refused_because() == "no_provider"
    provider.answer = object()
    monkeypatch.setattr(settings, "OPENPAYMENTS_COMPANY_IDS", f"{uuid4()}, {uuid4()}")
    assert await refused_because() == "not_in_pilot"
    monkeypatch.setattr(settings, "OPENPAYMENTS_COMPANY_IDS", f"{uuid4()}, {company}")
    assert (await client.post("/payments/signing-links", json={"order_ids": [draft]})).status_code == 409

    res = await client.post("/payments/signing-links", json={"order_ids": [order], "recipient_email": "Anna@Example.se", "note": "Oktober"})
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert (data["email_sent"], data["order_count"], data["total_amount"], data["currency"]) == (True, 1, 737.5, "SEK")
    token = data["url"].rsplit("/betala/", 1)[1]
    stored = (await session.execute(text("SELECT token_hash FROM payment_signing_links"))).scalar_one()
    assert stored == hashlib.sha256(token.encode()).hexdigest()
    assert mailed.calls

    [link] = (await client.get("/payments/signing-links")).json()["data"]
    assert (link["signing_link_id"], link["payment_order_ids"]) == (data["signing_link_id"], [order])
    assert token not in str(link)
    assert code(await client.post("/payments/signing-links", json={"order_ids": [order]})) == (409, "PAYMENT_SIGNING_LINK_ALREADY_OPEN")
    assert (await anonymous(app, "GET", f"/betala/{token}")).json()["data"]["state"] == "ready"

    url = f"/payments/signing-links/{data['signing_link_id']}"
    assert (await client.delete(url)).json()["data"]["cancelled"] is True
    assert (await client.get("/payments/signing-links")).json()["data"] == []
    assert (await anonymous(app, "GET", f"/betala/{token}")).status_code == 404


class TestSkattekonto:
  URL = "/payments/orders/skattekonto"

  @pytest.fixture(autouse=True)
  def prepare(self, monkeypatch: pytest.MonkeyPatch) -> AsyncSpy:
    return install(monkeypatch, order_prepare_skattekonto, "prepare_skattekonto_payment_order")["prepare_skattekonto_payment_order"]

  async def post(self, client: httpx.AsyncClient, **body: Any) -> httpx.Response:
    return await client.post(self.URL, json={"cash_account_id": ACCOUNT, **body})

  @staticmethod
  def preview(amount: int) -> Any:
    return SimpleNamespace(ok=True, dry_run=True, preview={"amount": amount}, data=None)

  async def test_answers_400_for_a_missing_account_an_amount_of_zero_or_less_and_a_date_that_is_no_date(
    self, client: httpx.AsyncClient, company: UUID, prepare: AsyncSpy
  ) -> None:
    assert (await client.post(self.URL, json={})).status_code == 400
    for body in ({"cash_account_id": "acct-1"}, {"amount": 0}, {"amount": -1}, {"execution_date": "11/11/2026"}):
      assert (await self.post(client, **body)).status_code == 400
    assert prepare.calls == []

  async def test_creates_the_draft_and_answers_201_with_it(self, client: httpx.AsyncClient, company: UUID, user: User, prepare: AsyncSpy) -> None:
    data = {"order": {"id": "order-1", "purpose": "skattekonto"}, "warnings": [], "replaced_draft_ids": []}
    prepare.answer = ok(data)
    res = await self.post(client, amount=11000, execution_date="2026-11-11")
    assert (res.status_code, res.json()["data"]) == (201, data)
    op, input_ = prepare.last
    assert ctx_ids(op) == (company, user.id)
    assert (input_["cashAccountId"], input_["amount"], input_["executionDate"], input_["dryRun"]) == (ACCOUNT, 11000, "2026-11-11", False)
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", input_["today"])

  async def test_answers_the_preview_of_a_dry_run_with_200_defaults_left_to_the_service(
    self, client: httpx.AsyncClient, company: UUID, prepare: AsyncSpy
  ) -> None:
    prepare.answer = self.preview(11000)
    res = await self.post(client, dry_run=True)
    assert (res.status_code, res.json()["data"]) == (200, {"amount": 11000})
    input_ = prepare.last[1]
    assert (input_["amount"], input_["executionDate"], input_["dryRun"]) == (None, None, True)

  async def test_answers_a_refusal_in_swedish_with_its_code(self, client: httpx.AsyncClient, company: UUID, prepare: AsyncSpy) -> None:
    prepare.answer = refused("SKATTEKONTO_PAYMENT_ALREADY_IN_PAYMENT", details={"payment_order_id": "signed-1"})
    res = await self.post(client)
    assert code(res) == (409, "SKATTEKONTO_PAYMENT_ALREADY_IN_PAYMENT")
    assert res.json()["error"]["message"] == "En betalning till Skatteverket väntar redan under Betalningar."

  async def test_answers_400_for_a_declaration_without_its_period_and_a_period_without_a_source(
    self, client: httpx.AsyncClient, company: UUID, prepare: AsyncSpy
  ) -> None:
    for body in (
      {"source": "vat_declaration", "year": 2026, "period": 3},
      {"source": "vat_declaration", "period_type": "quarterly", "year": 2026, "period": 6},
      {"source": "agi", "year": 2026},
      {"year": 2026, "month": 10},
      {"source": "moms"},
    ):
      assert (await self.post(client, **body)).status_code == 400
    assert prepare.calls == []

  async def test_hands_the_momsdeklaration_to_the_service_as_the_source(self, client: httpx.AsyncClient, company: UUID, prepare: AsyncSpy) -> None:
    prepare.answer = self.preview(77404)
    res = await self.post(client, source="vat_declaration", period_type="quarterly", year=2026, period=3, dry_run=True)
    assert (res.status_code, res.json()["data"]) == (200, {"amount": 77404})
    input_ = prepare.last[1]
    assert (input_["cashAccountId"], input_["amount"], input_["dryRun"]) == (ACCOUNT, None, True)
    assert input_["source"] == {"kind": "vat_declaration", "periodType": "quarterly", "year": 2026, "period": 3, "fiscalPeriodId": None}

  async def test_creates_the_draft_from_an_agi_and_no_source_is_the_next_charge(self, client: httpx.AsyncClient, company: UUID, prepare: AsyncSpy) -> None:
    prepare.answer = ok({"order": {"id": "order-1", "purpose": "skattekonto"}, "warnings": [], "replaced_draft_ids": [], "source": None, "balance": None})
    assert (await self.post(client, source="agi", year=2026, month=10)).status_code == 201
    assert prepare.last[1]["source"] == {"kind": "agi", "year": 2026, "month": 10}
    await self.post(client)
    assert prepare.last[1]["source"] is None

  async def test_hands_a_day_to_the_service_as_the_combined_source(self, client: httpx.AsyncClient, company: UUID, prepare: AsyncSpy) -> None:
    prepare.answer = self.preview(107972)
    assert (await self.post(client, source="due_date", due_date="2026-11-12", dry_run=True)).status_code == 200
    input_ = prepare.last[1]
    assert (input_["source"], input_["amount"], input_["dryRun"]) == ({"kind": "due_date", "dueDate": "2026-11-12"}, None, True)

  async def test_answers_400_for_a_bad_due_date_a_day_without_source_due_date_and_due_date_with_a_period(
    self, client: httpx.AsyncClient, company: UUID, prepare: AsyncSpy
  ) -> None:
    for body in (
      {"source": "due_date", "due_date": "2026-02-30"},
      {"source": "due_date", "due_date": "12/11/2026"},
      {"source": "due_date", "due_date": ""},
      {"source": "due_date"},
      {"due_date": "2026-11-12"},
      {"source": "due_date", "due_date": "2026-11-12", "year": 2026, "month": 10},
    ):
      assert (await self.post(client, **body)).status_code == 400
    assert prepare.calls == []

  async def test_answers_404_in_swedish_for_a_month_without_an_agi(self, client: httpx.AsyncClient, company: UUID, prepare: AsyncSpy) -> None:
    prepare.answer = refused("SKATTEKONTO_PAYMENT_AGI_NOT_FOUND", details={"tax_period": "2026-10"})
    res = await self.post(client, source="agi", year=2026, month=10)
    assert code(res) == (404, "SKATTEKONTO_PAYMENT_AGI_NOT_FOUND")
    assert res.json()["error"]["message"] == "Det finns ingen arbetsgivardeklaration för månaden. Skapa den under Lön först."


class TestAllowanceRequests:
  URL = "/payments/allowance-requests"

  @pytest.fixture(autouse=True)
  def mail(self, monkeypatch: pytest.MonkeyPatch) -> AsyncSpy:
    month = {"period": "2026-10", "payments_sent": 10, "included_payments": 25, "extra_offered": False, "unit_price_ore": 200}
    monkeypatch.setattr(usage, "get_bank_payments_usage", AsyncSpy(month))
    send = AsyncSpy(email.SendEmailResult(success=True, message_id="m-1"))
    monkeypatch.setattr(email, "_email_service", SimpleNamespace(is_configured=lambda: True, send_email=send))
    return send

  @staticmethod
  async def requests(session: AsyncSession) -> list[dict[str, Any]]:
    rows = await session.execute(text("SELECT id, company_id, requested_by, monthly_payments_wanted, message FROM bank_payment_allowance_requests"))
    return [dict(row) for row in rows.mappings()]

  @pytest.mark.parametrize(
    "body",
    [
      pytest.param({}, id="no number"),
      pytest.param({"monthly_payments_wanted": 0}, id="a number below one"),
      pytest.param({"monthly_payments_wanted": 12.5}, id="a fraction"),
      pytest.param({"monthly_payments_wanted": 40, "message": "x" * 2001}, id="a message that is too long"),
    ],
  )
  async def test_is_400_for_a_bad_body(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, body: Any) -> None:
    assert (await client.post(self.URL, json=body)).status_code == 400
    assert await self.requests(session) == []

  async def test_is_201_with_the_request_id_stored_in_the_persons_name_and_support_is_mailed(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mail: AsyncSpy
  ) -> None:
    await session.execute(text("UPDATE companies SET name = 'Bygg AB', org_number = '556677-8899' WHERE id = :c"), {"c": company})
    res = await client.post(self.URL, json={"monthly_payments_wanted": 40, "message": "  Vi betalar många <leverantörer>  "})
    assert res.status_code == 201
    [row] = await self.requests(session)
    assert res.json()["data"]["request_id"] == str(row.pop("id"))
    assert row == {"company_id": company, "requested_by": user.id, "monthly_payments_wanted": 40, "message": "Vi betalar många <leverantörer>"}
    options = mail.last[0]
    assert options.reply_to == user.email
    assert options.subject == "[fortknox bankbetalningar] Fler betalningar: Bygg AB"
    assert "Organisationsnummer: 556677-8899\n" in options.text
    assert "Använt 2026-10: 10 av 25\n" in options.text
    assert options.text.endswith("Höj taket i company_bank_payment_allowances och sätt handled_at på förfrågan.")
    assert "<p>Vi betalar många &lt;leverantörer&gt;</p>" in options.html

  async def test_is_409_for_a_second_request_while_the_companys_first_is_unanswered_and_younger_than_a_day(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mail: AsyncSpy
  ) -> None:
    async def request_made(at: datetime) -> None:
      await session.execute(text("DELETE FROM bank_payment_allowance_requests"))
      await session.execute(
        text("INSERT INTO bank_payment_allowance_requests (company_id, requested_by, created_at) VALUES (:c, :u, :at)"),
        {"c": company, "u": user.id, "at": at},
      )

    await request_made(datetime.now(UTC) - timedelta(hours=23))
    res = await client.post(self.URL, json={"monthly_payments_wanted": 40})
    assert code(res) == (409, "BANK_PAYMENTS_ALLOWANCE_REQUEST_OPEN")
    assert "redan en förfrågan" in res.json()["error"]["message"]
    assert len(await self.requests(session)) == 1
    assert mail.calls == []

    await request_made(datetime.now(UTC) - timedelta(hours=25))
    assert (await client.post(self.URL, json={"monthly_payments_wanted": 40})).status_code == 201

  async def test_is_503_when_the_mail_cannot_be_sent_and_the_request_is_removed_again(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, mail: AsyncSpy
  ) -> None:
    mail.answer = email.SendEmailResult(success=False, error="down")
    res = await client.post(self.URL, json={"monthly_payments_wanted": 40})
    assert code(res) == (503, "BANK_PAYMENTS_ALLOWANCE_REQUEST_NOT_SENT")
    assert await self.requests(session) == []


class TestRefusalOrder:
  """A refusal names the fields in the TS schema's order: the first three make the Swedish summary."""

  def test_the_skattekonto_orders_own_fields_come_before_the_sources(self) -> None:
    parsed = safe_parse(PrepareSkattekontoSchema, {"month": 13, "amount": 0, "source": "agi"})
    assert parsed.error is not None
    assert [i.path for i in parsed.error.issues] == [["cash_account_id"], ["amount"], ["month"]]

  def test_the_signing_method_comes_first(self) -> None:
    parsed = safe_parse(SigningMethodSchema, {"personal_number": 1, "psu_authoriser_id": 1})
    assert parsed.error is not None
    assert [i.path for i in parsed.error.issues] == [["method"], ["personal_number"], ["psu_authoriser_id"]]
