"""Port of the preparePaymentOrders half of src/lib/payments/orders/__tests__/prepare-lifecycle.test.ts (21 of its 29; the approval cases
are test_payments_order_approve.py), over real invoices, orders and create_payment_orders. The TS queued what the RPC answered: here the
database decides the payee check itself, so a case's warnings hold the check of the account too (payee_new on a first payment)."""

from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.cash_world import hidden
from api.tests.banking.payment_prepare_world import IBAN, PrepareWorld, refused
from api.tests.banking.test_payments_batch_service import bank_payment_order, decide_payee, insert_active_batch
from api.transactions.payments import initiation_provider, order_prepare
from api.transactions.payments.order_prepare import prepare_payment_orders
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

UNATTESTED = {"status": "registered", "approved_at": None}


class World(PrepareWorld):
  async def prepare(self, *invoices: str, **input_: Any) -> Any:
    return await prepare_payment_orders(self.ctx, {"supplierInvoiceIds": list(invoices), "cashAccountId": str(self.account), "today": "2026-09-30", **input_})

  async def policy(self, threshold: int) -> None:
    await self.settings(accounting_method="accrual")
    await self.session.execute(
      text("INSERT INTO company_attest_policies (company_id, enabled, threshold_amount, attesters) VALUES (:c, true, :t, ARRAY[CAST(:u AS uuid)])"),
      {"c": self.company, "t": threshold, "u": self.user},
    )

  async def confirm(self, payee_key: str, decision: str = "confirmed") -> None:
    await decide_payee(self.session, self.company, self.user, self.supplier, payee_key, decision)

  async def only_order(self) -> dict[str, Any]:
    [order] = await self.orders()
    return order


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  world = await World.build(session, company, user, monkeypatch)
  assert isinstance(world, World)
  return world


def codes(outcome: Any) -> set[str]:
  return {warning["code"] for warning in outcome.data["warnings"]}


class TestPreparePaymentOrders:
  async def test_builds_one_draft_per_payable_invoice_with_the_payment_file_rules_and_skips_the_rest(self, world: World) -> None:
    a = await world.invoice("F-a")
    b = await world.invoice("F-b", is_credit_note=True, status="credited")
    c = await world.invoice("F-c", currency="EUR")
    missing = str(uuid4())
    outcome = await world.prepare(a, b, c, missing)
    assert outcome.ok, outcome
    assert outcome.data["skipped"] == [
      {"supplier_invoice_id": b, "reason": "credit_note"},
      {"supplier_invoice_id": c, "reason": "foreign_currency"},
      {"supplier_invoice_id": missing, "reason": "not_found"},
    ]
    order = await world.only_order()
    assert [o["id"] for o in outcome.data["orders"]] == [str(order["id"])]
    assert (order["supplier_invoice_id"], order["user_id"], order["requested_execution_date"].isoformat()) == (UUID(a), world.user, "2026-10-20")
    debtor = order["debtor_snapshot"]
    assert [debtor[k] for k in ("iban", "bic", "bank_name", "affiliated_aspsp_id", "psu_type")] == [IBAN, "ESSESESS", "SEB", None, "business"]
    assert [str(order[k]) for k in ("amount", "payee_type", "payee_bankgiro", "payee_source", "reference_type", "reference")] == [
      "737.50",
      "bankgiro",
      "50501055",
      "supplier",
      "ocr",
      "4400112233",
    ]

  async def test_leaves_out_an_invoice_the_attest_policy_still_waits_on_and_keeps_the_attested_one(self, world: World) -> None:
    await world.policy(500)
    a, b = await world.invoice("F-a", **UNATTESTED), await world.invoice("F-b")
    c = await world.invoice("F-c", **UNATTESTED, total=100, remaining_amount=100)
    outcome = await world.prepare(a, b, c)
    assert outcome.data["skipped"] == [{"supplier_invoice_id": a, "reason": "attest_required"}]
    assert {o["supplier_invoice_id"] for o in outcome.data["orders"]} == {b, c}
    # Below the threshold attest is not required: today's warning stays.
    assert {"supplier_invoice_id": c, "code": "unattested"} in outcome.data["warnings"]

  async def test_stops_when_the_attest_policy_cannot_be_read_it_never_reads_as_no_policy(self, world: World) -> None:
    a = await world.invoice("F-a", **UNATTESTED)
    async with hidden(world.session, "company_attest_policies"):
      with pytest.raises(DBAPIError, match="company_attest_policies"):
        async with world.session.begin_nested():
          await world.prepare(a)
    assert await world.written() == (0, 0)

  async def test_with_the_policy_off_an_unattested_invoice_is_paid_and_nothing_warns(self, world: World) -> None:
    outcome = await world.prepare(await world.invoice("F-a", **UNATTESTED))
    assert (outcome.data["skipped"], len(outcome.data["orders"]), "unattested" in codes(outcome)) == ([], 1, False)

  async def test_kontantmetoden_an_unattested_invoice_is_paid_without_the_unattested_warning(self, world: World) -> None:
    await world.settings(accounting_method="cash")
    a = await world.invoice("F-a", **UNATTESTED)
    outcome = await world.prepare(a)
    assert (outcome.data["skipped"], "unattested" in codes(outcome)) == ([], False)
    dry = await world.prepare(a, dryRun=True)
    assert [(line["supplier_invoice_id"], line["warnings"]) for line in dry.preview["lines"]] == [(a, [])]

  async def test_faktureringsmetoden_with_the_attest_policy_on_the_dry_run_line_still_says_unattested(self, world: World) -> None:
    await world.policy(5000)
    a = await world.invoice("F-a", **UNATTESTED)
    dry = await world.prepare(a, dryRun=True)
    assert [(line["supplier_invoice_id"], line["warnings"]) for line in dry.preview["lines"]] == [(a, ["unattested"])]

  async def test_warns_from_what_the_database_decided_a_changed_account_names_the_other_one(self, world: World) -> None:
    a, b = await world.invoice("F-a", payee_bankgiro="5402-0102"), await world.invoice("F-b")
    # A person confirmed the invoice's account for the supplier; the card still pays the old one.
    await world.confirm("bankgiro:54020102")
    outcome = await world.prepare(a, b)
    assert {"supplier_invoice_id": a, "code": "payee_changed", "alternative_payee": "BG 5402-0102"} in outcome.data["warnings"]
    assert {"supplier_invoice_id": b, "code": "payee_new"} in outcome.data["warnings"]
    # The card is paid unless a person chose the invoice's account.
    assert {(o["payee_bankgiro"], o["payee_source"]) for o in await world.orders()} == {("50501055", "supplier")}

  async def test_pays_the_account_the_invoice_states_when_the_person_chose_it(self, world: World) -> None:
    a = await world.invoice("F-a", payee_bankgiro="5402-0102")
    await world.confirm("bankgiro:54020102")
    outcome = await world.prepare(a, useStatedPayeeFor=[a])
    assert outcome.ok, outcome
    order = await world.only_order()
    assert (order["payee_bankgiro"], order["payee_source"]) == ("54020102", "invoice")

  async def test_holds_an_invoice_whose_stated_account_nobody_confirmed_or_a_person_rejected_and_pays_the_rest(self, world: World) -> None:
    a = await world.invoice("F-a", payee_bankgiro="5402-0102")
    b = await world.invoice("F-b", payee_bankgiro="9020-0001")
    c = await world.invoice("F-c")
    await world.confirm("bankgiro:90200001", "rejected")
    outcome = await world.prepare(a, b, c)
    assert outcome.data["skipped"] == [
      {"supplier_invoice_id": a, "reason": "payee_unconfirmed"},
      {"supplier_invoice_id": b, "reason": "payee_rejected"},
    ]
    assert [o["supplier_invoice_id"] for o in outcome.data["orders"]] == [c]

  async def test_reads_no_decisions_when_no_invoice_states_an_account_the_card_lacks(self, world: World) -> None:
    a, b = await world.invoice("F-a", payee_bankgiro="5050-1055"), await world.invoice("F-b")
    async with hidden(world.session, "supplier_payee_confirmations"):
      assert (await world.prepare(a, b, dryRun=True)).ok

  async def test_skips_invoices_in_an_open_payment_file_or_an_open_order_before_calling_the_database(self, world: World) -> None:
    a, b = await world.invoice("F-a"), await world.invoice("F-b")
    await insert_active_batch(world.session, world.company, world.user, a)
    await world.session.execute(text("UPDATE cash_accounts SET is_primary = true WHERE id = :id"), {"id": world.account})
    await bank_payment_order(world.session, world.company, world.user, b, "executed")
    world.refusing("create_payment_orders", "called")
    assert refused(await world.prepare(a, b)) == (
      "PAYMENT_ORDERS_INELIGIBLE",
      {"skipped": [{"supplier_invoice_id": a, "reason": "in_payment_file"}, {"supplier_invoice_id": b, "reason": "already_in_payment"}]},
    )

  async def test_replaces_a_draft_nobody_approved_instead_of_refusing_the_invoice(self, world: World) -> None:
    a = await world.invoice("F-a")
    old = (await world.prepare(a)).data["orders"][0]["id"]
    preview = await world.prepare(a, dryRun=True)
    assert preview.preview["replaces_drafts"] == 1
    assert (await world.row(UUID(old)))["status"] == "draft"

    outcome = await world.prepare(a)
    assert outcome.data["replaced_draft_ids"] == [old]
    assert [o["id"] for o in outcome.data["orders"]] == [str((await world.only_order())["id"])] != [old]
    row = await world.row(UUID(old))
    assert (row["status"], row["cancelled_by"], row["cancelled_at"] is not None) == ("cancelled", world.user, True)
    event = (await world.events(UUID(old)))[-1]
    assert (event["event_type"], event["from_status"], event["detail"]) == ("cancelled", "draft", {"replaced_by_new_draft": True})

  async def test_still_skips_an_invoice_whose_order_a_person_approved_or_the_bank_may_hold(self, world: World) -> None:
    a = await world.invoice("F-a")
    live = (await world.prepare(a)).data["orders"][0]["id"]
    await world.session.execute(text("UPDATE payment_orders SET status = 'approved' WHERE id = :id"), {"id": live})
    assert refused(await world.prepare(a)) == (
      "PAYMENT_ORDERS_INELIGIBLE",
      {"skipped": [{"supplier_invoice_id": a, "reason": "already_in_payment"}]},
    )
    assert (await world.row(UUID(live)))["status"] == "approved"

  async def test_refuses_an_account_that_cannot_pay_and_a_company_without_a_provider(self, world: World) -> None:
    a = await world.invoice("F-a")
    await world.change("cash_accounts", world.account, {"currency": "EUR"})
    assert refused(await world.prepare(a)) == ("PAYMENT_ORDERS_ACCOUNT_NOT_PAYABLE", {"reason": "not_sek"})

    async def none(_company_id: Any) -> None:
      return None

    world.monkeypatch.setattr(initiation_provider, "get_payment_initiation_provider", none)
    assert refused(await world.prepare(a))[0] == "PAYMENTS_UNAVAILABLE"

  async def test_refuses_an_empty_selection(self, world: World) -> None:
    assert refused(await world.prepare()) == ("PAYMENT_ORDERS_EMPTY_SELECTION", None)

  @pytest.mark.parametrize(
    ("rpc_code", "code"),
    [
      ("already_in_payment", "PAYMENT_ORDERS_ALREADY_IN_PAYMENT"),
      ("payee_mismatch", "PAYMENT_ORDERS_PAYEE_MISMATCH"),
      ("idempotency_mismatch", "PAYMENT_ORDERS_IDEMPOTENCY_MISMATCH"),
      ("invalid_payload", "VALIDATION_ERROR"),
      ("sandbox", "PAYMENTS_UNAVAILABLE"),
    ],
  )
  async def test_maps_the_database_refusal(self, world: World, rpc_code: str, code: str) -> None:
    world.refusing("create_payment_orders", rpc_code, [{"id": "a"}])
    outcome = await world.prepare(await world.invoice("F-a"))
    assert refused(outcome) == (code, {"rpc_code": rpc_code, "rpc_details": [{"id": "a"}]})

  async def test_never_prepares_a_bank_payment_from_the_sandbox(self, world: World) -> None:
    await world.settings(is_sandbox=True)
    assert refused(await world.prepare(await world.invoice("F-a"))) == ("PAYMENTS_UNAVAILABLE", {"reason": "sandbox"})
    assert await world.written() == (0, 0)

  async def test_pays_a_saturday_due_date_on_the_friday_before_not_the_monday_after(self, world: World) -> None:
    outcome = await world.prepare(await world.invoice("F-a", due_date="2026-11-07"), today="2026-11-02")
    assert (await world.only_order())["requested_execution_date"].isoformat() == "2026-11-06"
    assert "date_moved" not in codes(outcome)

  async def test_moves_a_weekend_or_holiday_date_to_the_next_banking_day_and_says_so(self, world: World) -> None:
    a = await world.invoice("F-a", due_date="2026-10-10")  # a Saturday, already passed on the 11th
    outcome = await world.prepare(a, today="2026-10-11")
    assert (await world.only_order())["requested_execution_date"].isoformat() == "2026-10-12"
    assert {"supplier_invoice_id": a, "code": "date_moved", "from": "2026-10-11", "to": "2026-10-12"} in outcome.data["warnings"]
    preview = await world.prepare(a, executionDate="2027-01-01", today="2026-10-11", dryRun=True)
    [line] = preview.preview["lines"]
    assert (line["requested_execution_date"], line["date_moved_from"]) == ("2027-01-04", "2027-01-01")

  async def test_never_dates_a_payment_today_an_invoice_due_today_goes_to_the_next_banking_day(self, world: World) -> None:
    a = await world.invoice("F-a", due_date="2026-10-12")  # a Monday, due today
    outcome = await world.prepare(a, today="2026-10-12")
    assert (await world.only_order())["requested_execution_date"].isoformat() == "2026-10-13"
    assert {"supplier_invoice_id": a, "code": "date_moved", "from": "2026-10-12", "to": "2026-10-13"} in outcome.data["warnings"]

  async def test_refuses_an_execution_date_in_the_past(self, world: World) -> None:
    outcome = await world.prepare(str(uuid4()), executionDate="2026-09-01")
    assert refused(outcome) == ("VALIDATION_ERROR", {"field": "execution_date", "reason": "in_the_past"})

  async def test_answers_each_dry_run_line_with_its_invoice_document_beside_the_payment(self, world: World) -> None:
    document = uuid4()
    await world.session.execute(
      text("""INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, mime_type, file_size_bytes, sha256_hash)
              VALUES (:id, :u, :c, :p, 'derome.pdf', 'application/pdf', 3, :h)"""),
      {"id": document, "u": world.user, "c": world.company, "p": f"documents/{document}.pdf", "h": uuid4().hex},
    )
    # The document states another account than the card (the card is paid) and an OCR that fails its check.
    a = await world.invoice("F-a", document_id=document, payee_bankgiro="5402-0102", payment_reference="4400112234")
    # The document states the card's account and the OCR that is paid.
    b = await world.invoice("F-b", document_id=document, payee_bankgiro="5050-1055")
    # No document, nothing stated beyond the OCR.
    c = await world.invoice("F-c")
    # A person confirmed the invoice's account for the supplier, so it is not held back.
    await world.confirm("bankgiro:54020102")
    preview = (await world.prepare(a, b, c, dryRun=True)).preview
    lines = preview["lines"]
    assert [line["supplier_invoice_id"] for line in lines] == [a, b, c]
    assert (lines[0]["payee"]["label"], lines[0]["reference"]) == ("BG 5050-1055", {"type": "message", "value": "F-a"})
    stated = {**lines[0]["document"], "amount": str(lines[0]["document"]["amount"])}
    assert stated == {
      "document_id": str(document),
      "mime_type": "application/pdf",
      "file_name": "derome.pdf",
      "payee": "BG 5402-0102",
      "reference": "4400112234",
      "amount": "737.5",
      "currency": "SEK",
      "due_date": "2026-10-20",
      "checks": {"payee": "differs", "reference": "differs"},
    }
    assert (lines[1]["document"]["payee"], lines[1]["document"]["checks"]) == ("BG 5050-1055", {"payee": "same", "reference": "same"})
    third = lines[2]["document"]
    assert (third["document_id"], third["payee"], third["checks"]) == (None, None, {"payee": "missing", "reference": "same"})
    assert (str(preview["total_amount"]), preview["currency"]) == ("2212.5", "SEK")
    # Nothing is written.
    assert await world.written() == (0, 0)

  async def test_reads_no_documents_when_it_creates_the_drafts_the_document_is_for_the_preview(self, world: World) -> None:
    async def unread(*_: Any) -> Any:
      raise AssertionError("the documents were read")

    world.monkeypatch.setattr(order_prepare, "load_invoice_document_facts", unread)
    assert (await world.prepare(await world.invoice("F-a"))).ok
