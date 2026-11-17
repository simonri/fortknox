"""Port of src/app/api/transactions/[id]/match-batch/__tests__/route.test.ts (15): POST /transactions/{id}/match-batch.

The TS mocked clearSettledInvoiceSuggestions and the event bus (recorded by `recorder`), the explaining-voucher
detector, findCashMethodUnbookedAllocations and appendProcessingHistory (replaced the same way here, recorded by
`seams`), and answered the match_batch_allocate RPC from the queue: reconciliation's RPC is a stub, so `seams` answers
it with the queued envelope and records its calls. The rows the route re-reads for the events (the transaction, the
invoices, the payment rows that name the applied amount) are database rows. invoicing's guard, its details block, its
override record and the batch suggestion cleanup run as their TS bodies (batch_fakes).
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.audit import processing_history
from api.invoices import service as invoices_service
from api.models.user import User
from api.reconciliation import service as reconciliation_service
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.banking.match_fakes import Recorder, insert_invoice, insert_supplier_invoice, recorder
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["recorder"]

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
    self.rpc_calls: list[tuple[Any, ...]] = []
    self.explaining: Any = None
    self.detect_error: Exception | None = None
    self.detect_calls: list[tuple[Any, ...]] = []
    self.cash_answer: dict[str, Any] = {"ok": True, "unbooked": []}
    self.cash_calls: list[tuple[Any, ...]] = []
    self.history: list[Any] = []


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> Seams:
  s = Seams()

  async def rpc(session: Any, transaction_id: Any, allocations: Any, company_id: Any) -> Any:
    s.rpc_calls.append((transaction_id, allocations, company_id))
    if s.rpc_error is not None:
      raise s.rpc_error
    return s.rpc_answer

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
  monkeypatch.setattr(invoices_service, "detect_explaining_voucher_set_for_transaction", detect)
  monkeypatch.setattr(invoices_service, "find_cash_method_unbooked_allocations", cash)
  monkeypatch.setattr(processing_history, "append_processing_history_with_session", append)
  return s


async def tx(session: AsyncSession, company: UUID, user: User, amount: Any, day: date = date(2026, 5, 20)) -> UUID:
  async with replica(session):
    return await insert_transaction(session, company, user.id, amount=Decimal(str(amount)), tx_date=day)


async def payment_row(session: AsyncSession, table: str, company: UUID, user: User, column: str, invoice_id: UUID, amount: Any) -> UUID:
  payment_id = uuid4()
  async with replica(session):
    await session.execute(
      text(f"INSERT INTO {table} (id, user_id, company_id, {column}, payment_date, amount, currency) VALUES (:id, :u, :c, :inv, '2026-05-20', :amount, 'SEK')"),
      {"id": payment_id, "u": user.id, "c": company, "inv": invoice_id, "amount": amount},
    )
  return payment_id


def post(client: httpx.AsyncClient, tx_id: Any, body: Any) -> Any:
  return client.post(f"/transactions/{tx_id}/match-batch", json=body)


def customer(invoice_id: Any, amount: Any) -> dict[str, Any]:
  return {"kind": "customer_invoice", "invoice_id": str(invoice_id), "amount": amount}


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

  async def test_maps_a_raw_rpc_error_to_batch_rpc_failed(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    inv = await insert_invoice(session, company, user.id)
    seams.rpc_error = RuntimeError("connection dropped")
    res = await post(client, uuid4(), {"allocations": [customer(inv, 1000)]})
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "BATCH_RPC_FAILED"

  async def test_refuses_a_quote_in_the_allocation_list_before_the_rpc_runs(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    inv = await insert_invoice(session, company, user.id, document_type="quote")
    res = await post(client, uuid4(), {"allocations": [customer(inv, 1000)]})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MATCH_INVOICE_NOT_INVOICE_TYPE"
    assert seams.rpc_calls == []

  async def test_refuses_unbooked_invoices_under_kontantmetoden_before_the_rpc_can_clear_1510(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, recorder: Recorder
  ) -> None:
    inv = await insert_invoice(session, company, user.id)
    seams.cash_answer = {"ok": True, "unbooked": [{"kind": "customer_invoice", "id": str(inv), "invoice_number": "231"}]}
    res = await post(client, uuid4(), {"allocations": [customer(inv, 1000)]})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "BATCH_CASH_METHOD_UNBOOKED_INVOICE"
    assert res.json()["error"]["details"]["invoices"][0]["id"] == str(inv)
    assert seams.cash_calls == [(str(company), [customer(inv, 1000)])]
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
