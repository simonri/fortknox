"""Ports of src/lib/collections/__tests__/case-readout.test.ts, and of the caseForwardState cases of case-reload.test.ts (its
reloadUntilReported cases are the web's: apps/web/src/lib/collections/case-reload.test.ts)."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.invoices.collection_forwarding import case_forward_state, load_case_forward_state
from api.invoices.collections_case import apply_case_snapshot, event_label_key, snapshot_case_patch, snapshot_events
from api.invoices.collections_rows import read_rows
from api.models.user import User
from api.tests.invoicing.collections_world import OPENED_AT, create_case_world
from api.tests.invoicing.conftest import insert_invoice
from sqlalchemy.ext.asyncio import AsyncSession


def make_snapshot(**overrides: Any) -> dict[str, Any]:
  return {
    "caseRef": "c-1",
    "caseNumber": "17",
    "invoiceRef": "inv-1",
    "stage": "reminder",
    "isOpen": True,
    "closeReason": None,
    "decisionKind": None,
    "providerState": "X",
    "providerStateLabel": "Påminnelse",
    "outstandingPrincipal": 1000,
    "outstandingTotal": 1060,
    "currency": "SEK",
    "nextActionDate": None,
    "nextActionLabel": None,
    "actions": ["pause"],
    "parentCaseRef": None,
    "events": [],
    "collectedPayments": [],
    "reportedPayments": [],
    "documents": [],
    "updatedAt": "2026-10-06T08:00:00Z",
    "raw": {},
    **overrides,
  }


def collected(ref: str, paid_at: str, total: int, capital: int, creditor_other: int, agency: int) -> dict[str, Any]:
  return {"paymentRef": ref, "paidAt": paid_at, "total": total, "capitalPaid": capital, "toCreditorOther": creditor_other, "toAgency": agency}


class TestSnapshotEvents:
  def test_reads_out_each_payment_to_the_provider_once_with_what_reduced_the_claim(self) -> None:
    events = snapshot_events(
      make_snapshot(
        collectedPayments=[collected("p-1", "2026-10-05", 1100, 1000, 40, 60), collected("p-2", "2026-10-06", 0, 0, 0, 0)],
        reportedPayments=[{"paymentRef": "ours", "amount": 200, "matchedAmount": 200, "date": "2026-10-01"}],
      )
    )
    assert events == [
      {
        "kind": "payment",
        "label": "collected",
        "direction": "from_debtor",
        "amount": 1100,
        "providerEventRef": "collected:p-1",
        "occurredAt": "2026-10-05T12:00:00.000Z",
        "raw": {"capital_paid": 1000, "to_creditor_other": 40, "to_agency": 60},
      }
    ]


class TestEventLabelKey:
  @pytest.mark.parametrize(
    ("kind", "label", "ref", "key"),
    [
      ("user_action", "pause", None, "event_action_pause"),
      ("payment_forwarded", "reported", "forward:x:reported", "event_forward_payment_forwarded_reported"),
      ("possible_payment", "paused", "sweep:h", "event_possible_payment_paused"),
      ("payment", "collected", "collected:p-1", "event_collected"),
      ("other", "mismatch_paused", "reconcile:c:t:mismatch_paused", "event_reconcile_mismatch_paused"),
      ("letter", "Påminnelse skickad", "ev-9", None),
    ],
  )
  def test_keys_the_rows_the_ledger_writes_and_leaves_the_provider_rows_as_written(self, kind: str, label: str, ref: str | None, key: str | None) -> None:
    assert event_label_key({"kind": kind, "label": label, "provider_event_ref": ref}) == key


class TestSnapshotCasePatch:
  def test_ends_the_automatic_pause_and_the_mismatch_when_the_provider_closes_the_case(self) -> None:
    row = {
      "id": "case-1",
      "stage": "paused",
      "is_open": True,
      "closed_at": None,
      "claim_amount": 1000,
      "paused_by_sweep": True,
      "pause_reason": "possible_payment",
      "outstanding_mismatch": 10,
      "provider_case_ref": "c-1",
    }
    closing = snapshot_case_patch(row, make_snapshot(stage="closed_paid", isOpen=False, closeReason="paid"), OPENED_AT)
    assert (closing["paused_by_sweep"], closing["pause_reason"], closing["outstanding_mismatch"]) == (False, None, None)
    assert "paused_by_sweep" not in snapshot_case_patch(row, make_snapshot(), OPENED_AT)


@pytest.mark.asyncio
class TestApplyCaseSnapshot:
  async def test_stores_each_payment_with_capital_the_provider_collected_itself_once_as_pending(self, session: AsyncSession, company: UUID, user: User) -> None:
    world = await create_case_world(session, company, user.id)
    row = await world.open_case()
    snapshot = make_snapshot(
      caseRef=row["provider_case_ref"],
      collectedPayments=[collected("p-1", "2026-10-05", 1060, 1000, 0, 60), collected("fees", "2026-10-05", 60, 0, 0, 60)],
      reportedPayments=[{"paymentRef": "ours", "amount": 200, "matchedAmount": 200, "date": "2026-10-04"}],
    )
    await apply_case_snapshot(session, row, snapshot)
    await apply_case_snapshot(session, row, snapshot)
    stored = await read_rows(session, "SELECT * FROM collection_collected_payments WHERE company_id = :c", c=company)
    assert [{k: p[k] for k in ("case_id", "invoice_id", "provider_payment_ref", "paid_at", "capital_paid", "to_agency", "status")} for p in stored] == [
      {
        "case_id": row["id"],
        "invoice_id": world.invoice,
        "provider_payment_ref": "p-1",
        "paid_at": "2026-10-05",
        "capital_paid": 1000,
        "to_agency": 60,
        "status": "pending",
      }
    ]
    assert len([e for e in await world.events("payment") if e["label"] == "collected"]) == 2


NOW = datetime(2026, 10, 6, 8, 1, tzinfo=UTC)


def forward(**overrides: Any) -> dict[str, Any]:
  return {"status": "pending", "next_attempt_at": None, "forwarded_at": None, "reverted_at": None, **overrides}


class TestCaseForwardState:
  @pytest.mark.parametrize(
    ("row", "in_flight"),
    [
      (forward(), True),
      (forward(status="revert_pending", forwarded_at="2026-10-06T07:00:00Z"), True),
      (forward(next_attempt_at="2026-10-06T08:05:00Z"), False),
      (forward(status="failed"), False),
    ],
  )
  def test_counts_a_report_or_revert_due_now_as_in_flight_not_one_waiting_for_its_retry(self, row: dict[str, Any], in_flight: bool) -> None:
    assert case_forward_state([row], None, NOW).in_flight is in_flight

  @pytest.mark.parametrize(
    ("row", "snapshot_at", "reported_since"),
    [
      (forward(status="forwarded", forwarded_at="2026-10-06T08:00:30Z"), "2026-10-06T08:00:00Z", True),
      (forward(status="forwarded", forwarded_at="2026-10-06T07:59:00Z"), "2026-10-06T08:00:00Z", False),
      (forward(status="reverted", reverted_at="2026-10-06T08:00:10Z"), "2026-10-06T08:00:00Z", True),
      (forward(status="forwarded", forwarded_at="2026-10-06T07:00:00Z"), None, True),
    ],
  )
  def test_knows_when_a_report_reached_the_provider_after_the_snapshot(self, row: dict[str, Any], snapshot_at: str | None, reported_since: bool) -> None:
    assert case_forward_state([row], snapshot_at, NOW).reported_since is reported_since

  @pytest.mark.asyncio
  async def test_reads_the_cases_own_forwards(self, session: AsyncSession, company: UUID, user: User) -> None:
    world = await create_case_world(session, company, user.id)
    case = await world.open_case()
    amounts = {"subtotal": Decimal(-80), "vat_amount": Decimal(-20), "total": Decimal(-100)}
    # The database queues the credit note on the open case.
    await insert_invoice(
      session, company, user.id, status="sent", invoice_number="K-1", customer_id=UUID(world.customer), credited_invoice_id=UUID(world.invoice), **amounts
    )
    state = await load_case_forward_state(session, company, case["id"], case["last_synced_at"], NOW)
    assert (state.in_flight, state.reported_since) == (True, False)
    other = await load_case_forward_state(session, company, str(company), None, NOW)
    assert (other.in_flight, other.reported_since) == (False, False)
