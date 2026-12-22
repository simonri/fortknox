"""Port of src/app/api/transactions/[id]/match-batch/__tests__/route.test.ts (42) at f55bc8614: POST
/transactions/{id}/match-batch.

The TS mocked clearSettledInvoiceSuggestions and the event bus (recorded by `recorder`), the explaining-voucher
detector, the kontantmetoden guard and its plan, the account checks and appendProcessingHistory (replaced the same way
here, recorded by `seams`), and answered the match_batch_allocate RPC from the queue: `seams` answers it with the
queued envelope and records its calls, whether the port calls the function or the engine door in front of it
(commit_match_batch_allocation). The rows the route reads (the transaction, the invoices, the payment rows, the chart)
are database rows. journal_entry.committed is the RPC's own commit_entry announcing the verifikat, so with the RPC
answered here it is not among the recorded events.

The cases match-batch.ts gained since b0b481b9d are behind_pin on its row (banking.delta.19).
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.accounts import account_backfill, account_validation
from api.audit import processing_history
from api.bookkeeping import engine
from api.invoices import service as invoices_service
from api.models.user import User
from api.reconciliation import service as reconciliation_service
from api.reconciliation.limits import MAX_BANK_ROW_SPLIT
from api.tests.banking.conftest import fetch_row, insert_cash_account, insert_transaction, replica
from api.tests.banking.match_fakes import Recorder, insert_customer, insert_invoice, insert_supplier_invoice, recorder
from api.tests.ledger.conftest import anonymous
from api.tests.port_manifest import behind_pin
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["recorder"]

AT_PIN = behind_pin("files", "src/lib/transactions/match-batch.ts", "matchTransactionBatch at f55bc8614")
PREVIEW_AT_PIN = behind_pin("files", "src/lib/invoices/batch-allocation-preview.ts", "the preview's fee and debt lines")

JE_A = "55555555-5555-4555-8555-555555555555"
JE_B = "66666666-6666-4666-8666-666666666666"
EXPLAINING_SET = {
  "vouchers": [
    {
      "journal_entry_id": JE_A,
      "voucher_label": "A57",
      "entry_date": "2026-07-31",
      "description": "Inbetalning kundfaktura 063",
      "source_type": "invoice_paid",
      "amount": 62500,
      "bank_account_number": "1930",
    },
    {
      "journal_entry_id": JE_B,
      "voucher_label": "A58",
      "entry_date": "2026-07-31",
      "description": "Inbetalning kundfaktura 064",
      "source_type": "invoice_paid",
      "amount": 25750,
      "bank_account_number": "1930",
    },
  ],
  "total": 88250,
  "bank_account_number": "1930",
  "same_date": True,
}


class Seams:
  def __init__(self) -> None:
    self.rpc_answer: Any = None
    self.rpc_error: Exception | None = None
    self.rpc_calls: list[dict[str, Any]] = []
    self.explaining: Any = None
    self.detect_error: Exception | None = None
    self.detect_calls: list[tuple[Any, ...]] = []
    self.cash_answer: dict[str, Any] = {"ok": True, "unbooked": []}
    self.cash_calls: list[tuple[Any, ...]] = []
    # planBatchCashLines, reached only when the guard names unbooked invoices, and the engine's own account checks.
    self.plan_answer: dict[str, Any] = {"ok": True, "cashLines": {}}
    self.plan_calls: list[tuple[Any, ...]] = []
    self.unresolvable: list[str] = []
    self.unresolvable_calls: list[Any] = []
    self.backfill_calls: list[Any] = []
    self.history: list[Any] = []


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> Seams:
  s = Seams()

  async def answer(call: dict[str, Any]) -> Any:
    s.rpc_calls.append(call)
    if s.rpc_error is not None:
      raise s.rpc_error
    return s.rpc_answer

  async def rpc(session: Any, transaction_id: Any, allocations: Any, company_id: Any, user_id: Any = None, **lines: Any) -> Any:
    return await answer({"transaction_id": transaction_id, "allocations": allocations, **lines})

  async def door(session: Any, company_id: Any, user_id: Any, input_: Any) -> Any:
    return await answer(dict(input_))

  async def plan(session: Any, company_id: Any, transaction_id: Any, allocations: Any, unbooked: Any) -> Any:
    s.plan_calls.append((str(company_id), str(transaction_id), allocations, unbooked))
    return s.plan_answer

  async def unresolvable(session: Any, company_id: Any, accounts: Any) -> list[str]:
    s.unresolvable_calls.append(list(accounts))
    return s.unresolvable

  async def backfill(session: Any, company_id: Any, user_id: Any, accounts: Any) -> list[str]:
    s.backfill_calls.append(list(accounts))
    return []

  async def detect(session: Any, company_id: Any, transaction: Any) -> Any:
    s.detect_calls.append((company_id, transaction))
    if s.detect_error is not None:
      raise s.detect_error
    return s.explaining

  async def cash(session: Any, company_id: Any, allocations: Any) -> Any:
    s.cash_calls.append((company_id, allocations))
    return s.cash_answer

  async def append(session: Any, event: Any) -> UUID:
    s.history.append(event)
    return uuid4()

  monkeypatch.setattr(reconciliation_service, "match_batch_allocate", rpc)
  # raising=False: the doors banking.delta.19 calls, not all of them ported yet.
  monkeypatch.setattr(engine, "commit_match_batch_allocation", door, raising=False)
  monkeypatch.setattr(invoices_service, "plan_batch_cash_lines", plan, raising=False)
  monkeypatch.setattr(account_validation, "find_unresolvable_accounts", unresolvable)
  monkeypatch.setattr(account_backfill, "backfill_standard_bas_accounts", backfill)
  monkeypatch.setattr(invoices_service, "detect_explaining_voucher_set_for_transaction", detect)
  monkeypatch.setattr(invoices_service, "find_cash_method_unbooked_allocations", cash)
  monkeypatch.setattr(processing_history, "append_processing_history_with_session", append)
  return s


async def tx(session: AsyncSession, company: UUID, user: User, amount: Any, day: date = date(2026, 5, 20), **columns: Any) -> UUID:
  async with replica(session):
    return await insert_transaction(session, company, user.id, amount=Decimal(str(amount)), tx_date=day, **columns)


async def active_account(session: AsyncSession, company: UUID, user: User, number: str) -> None:
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance, is_active)
      VALUES (:u, :c, :n, 'Konto', :cls, :grp, :ty, :nb, true) ON CONFLICT (company_id, account_number) DO UPDATE SET is_active = true
    """),
    {
      "u": user.id,
      "c": company,
      "n": number,
      "cls": int(number[0]),
      "grp": number[:2],
      "ty": {"1": "asset", "2": "liability"}.get(number[0], "expense"),
      "nb": "credit" if number[0] == "2" else "debit",
    },
  )


async def payment_row(session: AsyncSession, table: str, company: UUID, user: User, column: str, invoice_id: UUID, amount: Any) -> UUID:
  payment_id = uuid4()
  async with replica(session):
    await session.execute(
      text(f"INSERT INTO {table} (id, user_id, company_id, {column}, payment_date, amount, currency) VALUES (:id, :u, :c, :inv, '2026-05-20', :amount, 'SEK')"),
      {"id": payment_id, "u": user.id, "c": company, "inv": invoice_id, "amount": amount},
    )
  return payment_id


def post(client: httpx.AsyncClient, tx_id: Any, body: Any, query: str = "") -> Any:
  return client.post(f"/transactions/{tx_id}/match-batch{query}", json=body)


def customer(invoice_id: Any, amount: Any) -> dict[str, Any]:
  return {"kind": "customer_invoice", "invoice_id": str(invoice_id), "amount": amount}


def supplier(supplier_invoice_id: Any, amount: Any) -> dict[str, Any]:
  return {"kind": "supplier_invoice", "supplier_invoice_id": str(supplier_invoice_id), "amount": amount}


def lines_of(data: dict[str, Any]) -> list[tuple[str, float, float]]:
  return [(line["account_number"], line["debit"], line["credit"]) for line in data["expected_lines"]]


def envelope(**overrides: Any) -> dict[str, Any]:
  return {"ok": True, "journal_entry_id": "je-batch-1", "voucher_series": "A", "voucher_number": 12, "total_allocated": 1000, "leftover": 0, **overrides}


class TestMatchBatch:
  async def test_returns_400_when_allocations_is_missing(self, client: httpx.AsyncClient, company: UUID, seams: Seams) -> None:
    assert (await post(client, uuid4(), {})).status_code == 400

  async def test_returns_400_when_allocations_mix_customer_and_supplier_kinds(self, client: httpx.AsyncClient, company: UUID, seams: Seams) -> None:
    body = {"allocations": [customer(uuid4(), 500), {"kind": "supplier_invoice", "supplier_invoice_id": str(uuid4()), "amount": 500}]}
    assert (await post(client, uuid4(), body)).status_code == 400

  async def test_returns_200_with_the_rpc_result_on_the_happy_path(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user, 1000)
    inv = await insert_invoice(session, company, user.id, status="paid", total=1000, paid_amount=1000, remaining_amount=0)
    payment = await payment_row(session, "invoice_payments", company, user, "invoice_id", inv, 1000)
    seams.rpc_answer = envelope(
      tx_id=str(t),
      allocations=[
        {
          "kind": "customer_invoice",
          "invoice_id": str(inv),
          "payment_id": str(payment),
          "status": "paid",
          "paid_amount": 1000,
          "remaining_amount": 0,
          "amount": 1000,
        }
      ],
    )
    res = await post(client, t, {"allocations": [customer(inv, 1000)]})
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert (data["journal_entry_id"], data["voucher_number"], len(data["allocations"]), data["total_allocated"]) == ("je-batch-1", 12, 1, 1000)
    # Issue #1259: the allocation settled the invoice in full, so every OTHER transaction pointing at it is retired.
    assert recorder.cleared == [(str(company), "invoice", str(inv), {"exceptTransactionId": str(t)})]
    # Confirmed and, because it settled the invoice in full, the invoice.paid transition fires once.
    assert recorder.event_types() == ["invoice.match_confirmed", "invoice.paid"]
    paid = recorder.events[1].payload
    assert (str(paid.invoice["id"]), paid.invoice["status"]) == (str(inv), "paid")
    assert (paid.payment_amount, paid.payment_date, paid.user_id, paid.company_id) == (1000, "2026-05-20", str(user.id), str(company))

  async def test_retires_suggestions_only_for_the_allocations_that_settled_in_full(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user, -1400)
    si = await insert_supplier_invoice(session, company, user.id, status="paid", total=1000, paid_amount=1000, remaining_amount=0)
    si_partial = await insert_supplier_invoice(session, company, user.id, status="partially_paid", total=1000, paid_amount=400, remaining_amount=600)
    payment = await payment_row(session, "supplier_invoice_payments", company, user, "supplier_invoice_id", si, 1000)
    seams.rpc_answer = envelope(
      journal_entry_id="je-batch-2",
      voucher_number=13,
      tx_id=str(t),
      total_allocated=1400,
      allocations=[
        {
          "kind": "supplier_invoice",
          "supplier_invoice_id": str(si),
          "payment_id": str(payment),
          "status": "paid",
          "paid_amount": 1000,
          "remaining_amount": 0,
          "amount": 1000,
        },
        {
          "kind": "supplier_invoice",
          "supplier_invoice_id": str(si_partial),
          "payment_id": str(uuid4()),
          "status": "partially_paid",
          "paid_amount": 400,
          "remaining_amount": 600,
          "amount": 400,
        },
      ],
    )
    body = {
      "allocations": [
        {"kind": "supplier_invoice", "supplier_invoice_id": str(si), "amount": 1000},
        {"kind": "supplier_invoice", "supplier_invoice_id": str(si_partial), "amount": 400},
      ]
    }
    res = await post(client, t, body)
    assert res.status_code == 200, res.text
    # Only the fully settled one: a partially paid invoice is still matchable.
    assert recorder.cleared == [(str(company), "supplier_invoice", str(si), {"exceptTransactionId": str(t)})]
    assert recorder.event_types() == ["supplier_invoice.match_confirmed", "supplier_invoice.paid", "supplier_invoice.match_confirmed"]
    paid = recorder.events[1].payload
    assert (str(paid.supplier_invoice["id"]), paid.supplier_invoice["status"], paid.payment_amount) == (str(si), "paid", 1000)
    assert (paid.user_id, paid.company_id) == (str(user.id), str(company))

  async def test_maps_an_rpc_structured_failure_to_error_response_from_code(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    inv = await insert_invoice(session, company, user.id)
    seams.rpc_answer = {"ok": False, "code": "BATCH_OVERSHOOT", "details": {"invoice_id": str(inv), "requested": 2000, "remaining": 1000}}
    res = await post(client, uuid4(), {"allocations": [customer(inv, 2000)]})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "BATCH_OVERSHOOT"
    # A refusal posts no verifikat, so nothing is announced.
    assert recorder.events == []

  async def test_maps_a_raw_rpc_error_to_batch_rpc_failed(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    inv = await insert_invoice(session, company, user.id)
    seams.rpc_error = RuntimeError("connection dropped")
    res = await post(client, uuid4(), {"allocations": [customer(inv, 1000)]})
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "BATCH_RPC_FAILED"

  @AT_PIN
  async def test_refuses_a_foreign_bank_row_with_400_batch_foreign_currency_before_the_rpc_runs(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user, 1000, currency="EUR")
    inv = await insert_invoice(session, company, user.id)
    res = await post(client, t, {"allocations": [customer(inv, 1000)]})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "BATCH_FOREIGN_CURRENCY"
    assert "en faktura i taget" in res.json()["error"]["message"]
    assert seams.rpc_calls == []

  async def test_refuses_a_quote_in_the_allocation_list_before_the_rpc_runs(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    inv = await insert_invoice(session, company, user.id, document_type="quote")
    res = await post(client, uuid4(), {"allocations": [customer(inv, 1000)]})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_INVOICE_NOT_INVOICE_TYPE"
    assert seams.rpc_calls == []

  async def test_takes_a_rot_rut_payout_batch_of_150_invoices_and_still_refuses_a_quote_far_into_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    """crm#1144. The TS reads the ids in URL-safe slices (100 + 50); one SQL array carries them all."""
    buyer = await insert_customer(session, company, user.id)
    ids = [
      await insert_invoice(session, company, user.id, customer_id=buyer, total=500, invoice_number=f"F-{i}", document_type="quote" if i == 130 else "invoice")
      for i in range(150)
    ]
    res = await post(client, uuid4(), {"allocations": [customer(i, 500) for i in ids]})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_INVOICE_NOT_INVOICE_TYPE"
    assert res.json()["error"]["details"]["invoiceId"] == str(ids[130])
    assert seams.rpc_calls == []

  async def test_returns_400_for_one_allocation_more_than_max_bank_row_split_before_any_read(
    self, client: httpx.AsyncClient, company: UUID, seams: Seams, recorder: Recorder
  ) -> None:
    res = await post(client, uuid4(), {"allocations": [customer(uuid4(), 500) for _ in range(MAX_BANK_ROW_SPLIT + 1)]})
    assert res.status_code == 400
    assert seams.detect_calls == []
    assert seams.cash_calls == []
    assert seams.rpc_calls == []

  async def test_refuses_unbooked_invoices_under_kontantmetoden_before_the_rpc_can_clear_1510(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    inv = await insert_invoice(session, company, user.id)
    seams.cash_answer = {"ok": True, "unbooked": [{"kind": "customer_invoice", "id": str(inv), "invoice_number": "231"}]}
    seams.plan_answer = {"ok": False, "unsupported": "partial_payment", "invoiceId": str(inv)}
    res = await post(client, uuid4(), {"allocations": [customer(inv, 1000)]})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "BATCH_CASH_METHOD_UNBOOKED_INVOICE"
    assert res.json()["error"]["details"]["invoices"][0]["id"] == str(inv)
    assert seams.cash_calls == [(str(company), [customer(inv, 1000)])]
    assert seams.rpc_calls == []

  @AT_PIN
  async def test_says_why_the_samlingsverifikat_cannot_book_an_unbooked_kontantmetoden_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    """The second half of the TS case above: the refusal carries the plan's reason."""
    inv = await insert_invoice(session, company, user.id)
    seams.cash_answer = {"ok": True, "unbooked": [{"kind": "customer_invoice", "id": str(inv), "invoice_number": "231"}]}
    seams.plan_answer = {"ok": False, "unsupported": "partial_payment", "invoiceId": str(inv)}
    details = (await post(client, uuid4(), {"allocations": [customer(inv, 1000)]})).json()["error"]["details"]
    assert (details["unsupported"], details["invoice_id"]) == ("partial_payment", str(inv))

  @AT_PIN
  async def test_books_unbooked_kontantmetoden_invoices_paid_in_full_in_the_samlingsverifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    """crm#1539."""
    t = await tx(session, company, user, 1063)
    a = await insert_invoice(session, company, user.id, total=500, invoice_number="231")
    b = await insert_invoice(session, company, user.id, total=562.5, invoice_number="232")
    allocations = [customer(a, 500), customer(b, 563)]
    cash_lines = {
      str(a): [
        {"account_number": "3001", "debit_amount": 0, "credit_amount": 400},
        {"account_number": "2611", "debit_amount": 0, "credit_amount": 100},
      ],
      str(b): [
        {"account_number": "3001", "debit_amount": 0, "credit_amount": 450},
        {"account_number": "2611", "debit_amount": 0, "credit_amount": 112.5},
        {"account_number": "3740", "debit_amount": 0, "credit_amount": 0.5},
      ],
    }
    unbooked = [
      {"kind": "customer_invoice", "id": str(a), "invoice_number": "231"},
      {"kind": "customer_invoice", "id": str(b), "invoice_number": "232"},
    ]
    seams.cash_answer = {"ok": True, "unbooked": unbooked}
    seams.plan_answer = {"ok": True, "cashLines": cash_lines}
    seams.rpc_answer = envelope(
      journal_entry_id="je-batch-cash",
      voucher_number=13,
      tx_id=str(t),
      total_allocated=1063,
      cash_method=True,
      allocations=[
        {**customer(a, 500), "payment_id": str(uuid4()), "status": "paid", "paid_amount": 500, "remaining_amount": 0},
        {**customer(b, 563), "payment_id": str(uuid4()), "status": "paid", "paid_amount": 562.5, "remaining_amount": 0},
      ],
    )
    res = await post(client, t, {"allocations": allocations})
    assert res.status_code == 200, res.text
    assert res.json()["data"]["journal_entry_id"] == "je-batch-cash"
    assert [x["status"] for x in res.json()["data"]["allocations"]] == ["paid", "paid"]
    assert seams.plan_calls == [(str(company), str(t), allocations, unbooked)]
    # The standard accounts the lines book on are seeded as the engine seeds them.
    assert seams.unresolvable_calls == [["3001", "2611", "3740"]]
    assert seams.backfill_calls == [["3001", "2611", "3740"]]
    [call] = seams.rpc_calls
    assert (str(call["transaction_id"]), call["allocations"], call["cash_lines"]) == (str(t), allocations, cash_lines)

  @AT_PIN
  async def test_refuses_a_kontantmetoden_line_on_an_account_the_engine_cannot_resolve_before_the_rpc(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    inv = await insert_invoice(session, company, user.id)
    seams.cash_answer = {"ok": True, "unbooked": [{"kind": "customer_invoice", "id": str(inv), "invoice_number": "231"}]}
    seams.plan_answer = {"ok": True, "cashLines": {str(inv): [{"account_number": "3001", "debit_amount": 0, "credit_amount": 1000}]}}
    seams.unresolvable = ["3001"]
    res = await post(client, uuid4(), {"allocations": [customer(inv, 1000)]})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "BATCH_CASH_LINES_INVALID"
    assert seams.backfill_calls == []
    assert seams.rpc_calls == []

  async def test_fails_closed_when_the_kontantmetoden_check_cannot_run(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    inv = await insert_invoice(session, company, user.id)
    seams.cash_answer = {"ok": False, "error": {"message": "connection reset", "code": "08006"}}
    res = await post(client, uuid4(), {"allocations": [customer(inv, 1000)]})
    assert res.status_code >= 500
    assert seams.rpc_calls == []


class TestAlreadyExplainedGuard:
  async def happy(self, session: AsyncSession, company: UUID, user: User, seams: Seams) -> tuple[UUID, UUID]:
    t = await tx(session, company, user, 88250)
    inv = await insert_invoice(session, company, user.id, status="paid", total=88250, paid_amount=88250, remaining_amount=0)
    seams.rpc_answer = envelope(
      journal_entry_id="je-batch-9",
      voucher_number=59,
      tx_id=str(t),
      total_allocated=88250,
      allocations=[
        {
          "kind": "customer_invoice",
          "invoice_id": str(inv),
          "payment_id": str(uuid4()),
          "status": "paid",
          "paid_amount": 88250,
          "remaining_amount": 0,
          "amount": 88250,
        }
      ],
    )
    return t, inv

  async def test_refuses_with_409_and_the_vouchers_when_unlinked_vouchers_already_sum_to_the_row(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    seams.explaining = EXPLAINING_SET
    t = uuid4()
    inv = await insert_invoice(session, company, user.id)
    res = await post(client, t, {"allocations": [customer(inv, 88250)]})
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "BATCH_TX_POSSIBLE_DUPLICATE"
    assert [v["voucher_label"] for v in error["details"]["vouchers"]] == ["A57", "A58"]
    assert error["details"]["total"] == 88250
    assert error["details"]["force_rejected"] is False
    assert seams.detect_calls == [(str(company), str(t))]
    assert seams.rpc_calls == []

  async def test_books_anyway_when_force_true_echoes_exactly_the_reviewed_voucher_ids(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    seams.explaining = EXPLAINING_SET
    t, inv = await self.happy(session, company, user, seams)
    # Order must not matter.
    res = await post(client, t, {"allocations": [customer(inv, 88250)], "force": True, "expected_journal_entry_ids": [JE_B, JE_A]})
    assert res.status_code == 200, res.text
    assert len(seams.rpc_calls) == 1
    # Never silent: the honoured override leaves a behandlingshistorik record naming the vouchers (issue #2294).
    [recorded] = seams.history
    assert (str(recorded.company_id), recorded.aggregate_type, recorded.aggregate_id, recorded.event_type, dict(recorded.actor)) == (
      str(company),
      "BankTransaction",
      str(t),
      "BankTransactionDuplicateDismissed",
      {"type": "user", "id": str(user.id)},
    )
    assert (recorded.payload["dismissed_journal_entry_ids"], recorded.payload["via"]) == ([JE_A, JE_B], "dashboard_force")

  async def test_refuses_force_true_whose_ids_do_not_match_the_set_it_re_detects(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    seams.explaining = EXPLAINING_SET
    inv = await insert_invoice(session, company, user.id)
    res = await post(client, uuid4(), {"allocations": [customer(inv, 88250)], "force": True, "expected_journal_entry_ids": [JE_A]})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "BATCH_TX_POSSIBLE_DUPLICATE"
    assert res.json()["error"]["details"]["force_rejected"] is True
    assert seams.rpc_calls == []

  async def test_rejects_force_true_without_expected_journal_entry_ids_at_the_schema_400(
    self, client: httpx.AsyncClient, company: UUID, seams: Seams, recorder: Recorder
  ) -> None:
    res = await post(client, uuid4(), {"allocations": [customer(uuid4(), 88250)], "force": True})
    assert res.status_code == 400

  async def test_fails_open_when_the_detector_throws_the_rpc_still_decides(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    seams.detect_error = RuntimeError("ledger scan timed out")
    t, inv = await self.happy(session, company, user, seams)
    res = await post(client, t, {"allocations": [customer(inv, 88250)]})
    assert res.status_code == 200, res.text

  async def test_refuses_force_true_when_the_detector_throws_an_override_that_cannot_be_re_verified_is_never_honoured(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    seams.detect_error = RuntimeError("ledger scan timed out")
    inv = await insert_invoice(session, company, user.id)
    res = await post(client, uuid4(), {"allocations": [customer(inv, 88250)], "force": True, "expected_journal_entry_ids": [JE_A, JE_B]})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "BATCH_TX_EXPLAINED_CHECK_FAILED"
    assert res.json()["error"]["details"] == {"reason": "detector_failed", "force_rejected": True}
    assert seams.rpc_calls == []
    assert seams.history == []


async def two_invoices(session: AsyncSession, company: UUID, user: User) -> list[dict[str, Any]]:
  a = await insert_invoice(session, company, user.id, total=6000, invoice_number="F-1")
  b = await insert_invoice(session, company, user.id, total=4000, invoice_number="F-2")
  return [customer(a, 6000), customer(b, 4000)]


async def two_supplier_invoices(session: AsyncSession, company: UUID, user: User) -> list[dict[str, Any]]:
  a = await insert_supplier_invoice(session, company, user.id, total=6000, supplier_invoice_number="LF-1")
  b = await insert_supplier_invoice(session, company, user.id, total=4000, supplier_invoice_number="LF-2")
  return [supplier(a, 6000), supplier(b, 4000)]


async def assert_nothing_written(session: AsyncSession, t: UUID, seams: Seams, recorder: Recorder) -> None:
  assert seams.rpc_calls == []
  assert recorder.events == []
  assert (await fetch_row(session, "transactions", t))["journal_entry_id"] is None


class TestDryRun:
  async def test_answers_the_verifikat_the_request_would_post_and_writes_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    """Fortknox's own case: ?dry_run=true without the extra rows, so the route's flag is held before delta.19."""
    ca = await insert_cash_account(session, company, ledger_account="1931")
    t = await tx(session, company, user, 10000, cash_account_id=ca)
    allocations = await two_invoices(session, company, user)
    res = await post(client, t, {"allocations": allocations}, "?dry_run=true")
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert (data["total_allocated"], data["expected_lines_balanced"]) == (10000, True)
    assert sorted(lines_of(data)) == [("1510", 0, 4000), ("1510", 0, 6000), ("1931", 10000, 0)]
    await assert_nothing_written(session, t, seams, recorder)


class TestFeeRows:
  """Issue #131: a payment service's fee on the row, booked on a class 6 account without VAT; the invoices less the
  fees equal a payout."""

  FEES = [{"account": "6570", "amount": 1500, "description": "Stripe juni"}]

  async def test_401_without_a_session(self, app: FastAPI, seams: Seams) -> None:
    body = {"allocations": [customer(uuid4(), 6000)], "fees": self.FEES}
    assert (await anonymous(app, "POST", f"/transactions/{uuid4()}/match-batch", json=body)).status_code == 401
    assert seams.rpc_calls == []

  @pytest.mark.parametrize(
    "fees",
    [
      pytest.param([{"account": "4535", "amount": 1500}], id="class-4-account"),
      pytest.param([{"account": "6570", "amount": 1}] * 6, id="sixth-row"),
      pytest.param([{"account": "6570", "amount": 10000}], id="as-large-as-the-invoices"),
    ],
  )
  async def test_400_for_a_fee_the_contract_refuses(self, client: httpx.AsyncClient, company: UUID, seams: Seams, fees: Any) -> None:
    body = {"allocations": [customer(uuid4(), 6000), customer(uuid4(), 4000)], "fees": fees}
    assert (await post(client, uuid4(), body)).status_code == 400
    assert seams.rpc_calls == []

  async def test_404_batch_tx_not_found_on_a_dry_run_for_a_row_outside_the_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    allocations = await two_invoices(session, company, user)
    res = await post(client, uuid4(), {"allocations": allocations, "fees": self.FEES}, "?dry_run=true")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "BATCH_TX_NOT_FOUND"

  @AT_PIN
  @PREVIEW_AT_PIN
  async def test_dry_run_the_voucher_with_the_fee_line_on_the_rows_own_bank_account_and_nothing_written(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    ca = await insert_cash_account(session, company, ledger_account="1931")
    await active_account(session, company, user, "6570")
    t = await tx(session, company, user, 8500, date(2026, 6, 30), cash_account_id=ca, description="STRIPE PAYOUT")
    allocations = await two_invoices(session, company, user)
    res = await post(client, t, {"allocations": allocations, "fees": self.FEES}, "?dry_run=true")
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert (data["total_allocated"], data["total_fees"], data["expected_lines_balanced"]) == (10000, 1500, True)
    assert lines_of(data) == [("1510", 0, 6000), ("1510", 0, 4000), ("6570", 1500, 0), ("1931", 8500, 0)]
    await assert_nothing_written(session, t, seams, recorder)

  @AT_PIN
  async def test_dry_run_refuses_a_fee_account_the_chart_does_not_have_active(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user, 8500, date(2026, 6, 30))
    allocations = await two_invoices(session, company, user)
    res = await post(client, t, {"allocations": allocations, "fees": [{"account": "6040", "amount": 1500}]}, "?dry_run=true")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "BATCH_FEE_ACCOUNT_INVALID"
    assert res.json()["error"]["details"] == {"account": "6040"}

  @AT_PIN
  async def test_200_books_through_the_rpc_with_the_fee_lines_as_the_builder_makes_them_and_answers_total_fees(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user, 8500, date(2026, 6, 30))
    allocations = await two_invoices(session, company, user)
    seams.rpc_answer = envelope(journal_entry_id="je-fee-1", voucher_number=21, tx_id=str(t), allocations=[], total_allocated=10000, total_fees=1500)
    fees = [{"account": "6570", "amount": 1500, "description": "  Stripe juni "}]
    res = await post(client, t, {"allocations": allocations, "fees": fees})
    assert res.status_code == 200, res.text
    assert (res.json()["data"]["journal_entry_id"], res.json()["data"]["total_fees"]) == ("je-fee-1", 1500)
    [call] = seams.rpc_calls
    assert (str(call["transaction_id"]), call["allocations"]) == (str(t), allocations)
    assert call["fee_lines"] == self.FEES

  async def test_without_fee_rows_the_rpc_gets_no_fee_lines(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user, 10000)
    allocations = await two_invoices(session, company, user)
    seams.rpc_answer = envelope(journal_entry_id="je-fee-2", voucher_number=22, tx_id=str(t), allocations=[], total_allocated=10000)
    res = await post(client, t, {"allocations": allocations})
    assert res.status_code == 200, res.text
    assert "total_fees" not in res.json()["data"]
    assert not seams.rpc_calls[0].get("fee_lines")


class TestSupplierDebtRows:
  """crm#1954: one outgoing row pays supplier invoices registered here and invoices registered in the bookkeeping kept
  before (only in the 2440 balance an SIE import brought). The rest is a debit on 2440, not a fee."""

  DEBTS = [{"account": "2440", "amount": 18546.5, "description": "Fakturor före flytten"}]

  async def test_401_without_a_session(self, app: FastAPI, seams: Seams) -> None:
    body = {"allocations": [supplier(uuid4(), 6000)], "supplier_debts": self.DEBTS}
    assert (await anonymous(app, "POST", f"/transactions/{uuid4()}/match-batch", json=body)).status_code == 401
    assert seams.rpc_calls == []

  @pytest.mark.parametrize(
    "extra",
    [
      pytest.param({"allocations": [customer(uuid4(), 1000)], "supplier_debts": [{"account": "2440", "amount": 50}]}, id="customer-batch"),
      pytest.param({"supplier_debts": [{"account": "2650", "amount": 50}]}, id="outside-244x"),
      pytest.param({"supplier_debts": [{"account": "2440", "amount": 0}]}, id="zero-amount"),
      pytest.param({"fees": [{"account": "6570", "amount": 1}] * 3, "supplier_debts": [{"account": "2440", "amount": 1}] * 3}, id="sixth-extra-row"),
    ],
  )
  async def test_400_for_debt_rows_the_contract_refuses(self, client: httpx.AsyncClient, company: UUID, seams: Seams, extra: dict[str, Any]) -> None:
    body = {"allocations": [supplier(uuid4(), 6000), supplier(uuid4(), 4000)], **extra}
    assert (await post(client, uuid4(), body)).status_code == 400
    assert seams.rpc_calls == []

  async def test_404_batch_tx_not_found_on_a_dry_run_for_a_row_outside_the_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    allocations = await two_supplier_invoices(session, company, user)
    res = await post(client, uuid4(), {"allocations": allocations, "supplier_debts": self.DEBTS}, "?dry_run=true")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "BATCH_TX_NOT_FOUND"

  @AT_PIN
  @PREVIEW_AT_PIN
  async def test_dry_run_both_invoices_and_the_old_debt_debited_the_bank_credited_for_all_of_it_nothing_written(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    ca = await insert_cash_account(session, company, ledger_account="1931")
    await active_account(session, company, user, "2440")
    t = await tx(session, company, user, -28546.5, date(2026, 11, 18), cash_account_id=ca)
    allocations = await two_supplier_invoices(session, company, user)
    res = await post(client, t, {"allocations": allocations, "supplier_debts": self.DEBTS}, "?dry_run=true")
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert (data["total_allocated"], data["total_debts"], data["expected_description"], data["expected_lines_balanced"]) == (
      10000,
      18546.5,
      "Samlingsbetalning 2026-11-18",
      True,
    )
    assert "total_fees" not in data
    assert lines_of(data) == [("2440", 6000, 0), ("2440", 4000, 0), ("2440", 18546.5, 0), ("1931", 0, 28546.5)]
    await assert_nothing_written(session, t, seams, recorder)

  @AT_PIN
  async def test_dry_run_refuses_a_debt_account_the_chart_does_not_have_active(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user, -28546.5, date(2026, 11, 18))
    allocations = await two_supplier_invoices(session, company, user)
    res = await post(client, t, {"allocations": allocations, "supplier_debts": [{"account": "2448", "amount": 18546.5}]}, "?dry_run=true")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "BATCH_DEBT_ACCOUNT_INVALID"
    assert res.json()["error"]["details"] == {"account": "2448"}

  @AT_PIN
  async def test_dry_run_a_row_the_invoices_and_the_debt_rows_do_not_meet_is_batch_amount_below_tx_naming_the_debt_rows(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user, -28546.5, date(2026, 11, 18))
    allocations = await two_supplier_invoices(session, company, user)
    res = await post(client, t, {"allocations": allocations, "supplier_debts": [{"account": "2440", "amount": 500}]}, "?dry_run=true")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "BATCH_AMOUNT_BELOW_TX"
    assert res.json()["error"]["details"] == {"total_allocated": 10000, "total_debts": 500, "transaction_amount": 28546.5}

  @AT_PIN
  async def test_200_books_through_the_rpc_with_the_debt_lines_as_the_builder_makes_them_and_answers_total_debts(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user, -28546.5, date(2026, 11, 18))
    allocations = await two_supplier_invoices(session, company, user)
    seams.rpc_answer = envelope(
      journal_entry_id="je-debt-1", voucher_number=31, tx_id=str(t), allocations=[], total_allocated=10000, total_fees=0, total_debts=18546.5
    )
    debts = [{"account": "2440", "amount": 18546.5, "description": "  Fakturor före flytten "}]
    res = await post(client, t, {"allocations": allocations, "supplier_debts": debts})
    assert res.status_code == 200, res.text
    assert (res.json()["data"]["journal_entry_id"], res.json()["data"]["total_debts"]) == ("je-debt-1", 18546.5)
    assert "total_fees" not in res.json()["data"]
    [call] = seams.rpc_calls
    assert (str(call["transaction_id"]), call["allocations"]) == (str(t), allocations)
    assert call["debt_lines"] == self.DEBTS
    assert not call.get("fee_lines")

  async def test_without_debt_rows_the_rpc_gets_no_debt_lines(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    t = await tx(session, company, user, -10000)
    allocations = await two_supplier_invoices(session, company, user)
    seams.rpc_answer = envelope(journal_entry_id="je-debt-2", voucher_number=32, tx_id=str(t), allocations=[], total_allocated=10000)
    res = await post(client, t, {"allocations": allocations})
    assert res.status_code == 200, res.text
    assert "total_debts" not in res.json()["data"]
    assert not seams.rpc_calls[0].get("debt_lines")


class TestCustomerReceivableRows:
  """The customer side of the supplier debt rows: a Bankgirot deposit pays an invoice issued here and one issued in the
  bookkeeping kept before (only in the 1510 balance an SIE import brought). The rest is a credit on 1510."""

  RECEIVABLES = [{"account": "1510", "amount": 1250, "description": "Faktura 9001"}]

  async def deposit(self, session: AsyncSession, company: UUID, user: User, **columns: Any) -> tuple[UUID, list[dict[str, Any]]]:
    t = await tx(session, company, user, 4250, date(2026, 11, 24), description="BG INSÄTTNING", **columns)
    return t, [customer(await insert_invoice(session, company, user.id, total=3000), 3000)]

  async def test_401_without_a_session(self, app: FastAPI, seams: Seams) -> None:
    body = {"allocations": [customer(uuid4(), 3000)], "customer_receivables": self.RECEIVABLES}
    assert (await anonymous(app, "POST", f"/transactions/{uuid4()}/match-batch", json=body)).status_code == 401
    assert seams.rpc_calls == []

  @pytest.mark.parametrize(
    "extra",
    [
      pytest.param({"allocations": [supplier(uuid4(), 1000)], "customer_receivables": [{"account": "1510", "amount": 50}]}, id="supplier-batch"),
      pytest.param({"customer_receivables": [{"account": "1930", "amount": 50}]}, id="outside-151x"),
      pytest.param({"customer_receivables": [{"account": "1510", "amount": 0}]}, id="zero-amount"),
      pytest.param({"fees": [{"account": "6570", "amount": 1}] * 3, "customer_receivables": [{"account": "1510", "amount": 1}] * 3}, id="sixth-extra-row"),
    ],
  )
  async def test_400_for_receivable_rows_the_contract_refuses(self, client: httpx.AsyncClient, company: UUID, seams: Seams, extra: dict[str, Any]) -> None:
    assert (await post(client, uuid4(), {"allocations": [customer(uuid4(), 3000)], **extra})).status_code == 400
    assert seams.rpc_calls == []

  async def test_404_batch_tx_not_found_on_a_dry_run_for_a_row_outside_the_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    inv = await insert_invoice(session, company, user.id, total=3000)
    res = await post(client, uuid4(), {"allocations": [customer(inv, 3000)], "customer_receivables": self.RECEIVABLES}, "?dry_run=true")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "BATCH_TX_NOT_FOUND"

  @AT_PIN
  @PREVIEW_AT_PIN
  async def test_dry_run_the_invoice_and_the_old_receivable_credited_the_bank_debited_for_the_deposit_nothing_written(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    ca = await insert_cash_account(session, company, ledger_account="1931")
    await active_account(session, company, user, "1510")
    t, allocations = await self.deposit(session, company, user, cash_account_id=ca)
    res = await post(client, t, {"allocations": allocations, "customer_receivables": self.RECEIVABLES}, "?dry_run=true")
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert (data["total_allocated"], data["total_debts"], data["expected_description"], data["expected_lines_balanced"]) == (
      3000,
      1250,
      "Samlingsinbetalning 2026-11-24",
      True,
    )
    assert lines_of(data) == [("1510", 0, 3000), ("1510", 0, 1250), ("1931", 4250, 0)]
    assert data["expected_lines"][1]["description"] == "Faktura 9001"
    await assert_nothing_written(session, t, seams, recorder)

  @AT_PIN
  async def test_dry_run_refuses_a_receivable_account_the_chart_does_not_have_active(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    t, allocations = await self.deposit(session, company, user)
    res = await post(client, t, {"allocations": allocations, "customer_receivables": [{"account": "1518", "amount": 1250}]}, "?dry_run=true")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "BATCH_RECEIVABLE_ACCOUNT_INVALID"
    assert res.json()["error"]["details"] == {"account": "1518"}

  @AT_PIN
  async def test_dry_run_a_deposit_the_invoice_and_the_receivable_rows_do_not_meet_is_batch_amount_below_tx_naming_the_rows(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    t, allocations = await self.deposit(session, company, user)
    res = await post(client, t, {"allocations": allocations, "customer_receivables": [{"account": "1510", "amount": 500}]}, "?dry_run=true")
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "BATCH_AMOUNT_BELOW_TX"
    assert res.json()["error"]["details"] == {"total_allocated": 3000, "total_debts": 500, "transaction_amount": 4250}

  @AT_PIN
  async def test_200_books_through_the_rpc_with_the_receivable_rows_as_debt_lines_and_answers_total_debts(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    t, allocations = await self.deposit(session, company, user)
    seams.rpc_answer = envelope(
      journal_entry_id="je-recv-1", voucher_number=41, tx_id=str(t), allocations=[], total_allocated=3000, total_fees=0, total_debts=1250
    )
    rows = [{"account": "1510", "amount": 1250, "description": "  Faktura 9001 "}]
    res = await post(client, t, {"allocations": allocations, "customer_receivables": rows})
    assert res.status_code == 200, res.text
    assert (res.json()["data"]["journal_entry_id"], res.json()["data"]["total_debts"]) == ("je-recv-1", 1250)
    [call] = seams.rpc_calls
    assert (str(call["transaction_id"]), call["allocations"]) == (str(t), allocations)
    assert call["debt_lines"] == self.RECEIVABLES
    assert not call.get("fee_lines")


class TestExtraRowsBeforeTheLibBooksThem:
  """Not a case of route.test.ts: until match-batch.ts is at f55bc8614 (banking.delta.19, which removes this class with
  the route's guard) the lib reads the allocations only. Invoices that meet the bank row by themselves would book and
  silently drop the fee, debt or receivable rows, so the route refuses them."""

  @pytest.mark.parametrize("query", ["", "?dry_run=true"])
  @pytest.mark.parametrize("side", ["fees", "supplier_debts", "customer_receivables"])
  async def test_501_when_the_invoices_alone_meet_the_row_and_nothing_is_written(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder, side: str, query: str
  ) -> None:
    supplier_side = side == "supplier_debts"
    t = await tx(session, company, user, -10000 if supplier_side else 10000)
    allocations = await (two_supplier_invoices if supplier_side else two_invoices)(session, company, user)
    account = {"fees": "6570", "supplier_debts": "2440", "customer_receivables": "1510"}[side]
    seams.rpc_answer = envelope(tx_id=str(t), allocations=[], total_allocated=10000)
    res = await post(client, t, {"allocations": allocations, side: [{"account": account, "amount": 500}]}, query)
    assert res.status_code == 501
    assert res.json()["error"]["code"] == "NOT_IMPLEMENTED"
    await assert_nothing_written(session, t, seams, recorder)
