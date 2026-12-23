"""src/lib/bookkeeping/bank-line-business-events.ts, which the TS tests only through the doors that build its events."""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.bank_line_business_events import (
  bank_line_booking_business_event,
  bank_line_storno_business_event,
  inbox_item_booking_business_event,
  own_rows_storno_business_event,
)
from api.bookkeeping.link_basis import LinkBasisColumns

CREATED: LinkBasisColumns = {"link_basis": "user_created", "link_evidence": None}
APPROVED: LinkBasisColumns = {"link_basis": "agent_proposed_human_approved", "link_evidence": {"pending_operation_id": "op-1"}}


def row(**overrides: Any) -> dict[str, Any]:
  return {"id": "tx-1", "date": "2026-03-10", "amount": Decimal("-250.50"), "currency": "SEK", "amount_sek": None, "exchange_rate": None, **overrides}


def test_a_bank_line_records_its_magnitude_its_direction_and_its_own_date() -> None:
  assert bank_line_booking_business_event(row()) == {
    "kind": "bank.categorized",
    "category": None,
    "occurredOn": "2026-03-10",
    "subject": {"type": "transaction", "id": "tx-1"},
    "currency": "SEK",
    "amount": Decimal("250.50"),
    "amountSek": Decimal("250.50"),
    "taxAmounts": [],
    "evidence": {"direction": "out"},
    "pendingOperationId": None,
    "mappingVersion": None,
    "jurisdiction": "SE",
  }
  assert bank_line_booking_business_event(row(amount=Decimal(10)))["evidence"] == {"direction": "in"}


@pytest.mark.parametrize(
  ("fields", "currency", "sek"),
  [
    ({"currency": "EUR", "amount_sek": Decimal(-2800)}, "EUR", Decimal(2800)),
    ({"currency": "EUR", "exchange_rate": Decimal(10)}, "EUR", Decimal(2505)),
    ({"currency": "EUR"}, "EUR", None),
    ({"currency": None}, "SEK", Decimal("250.50")),
  ],
)
def test_the_sek_amount_is_none_when_the_row_has_no_honest_one(fields: dict[str, Any], currency: str, sek: Decimal | None) -> None:
  event = bank_line_booking_business_event(row(**fields))
  assert (event["currency"], event["amountSek"]) == (currency, sek)


def test_the_evidence_names_what_the_door_saw_its_document_before_the_rows() -> None:
  event = bank_line_booking_business_event(row(document_id="doc-tx"), {"link_basis": APPROVED, "inbox_item_id": "in-1", "document_id": "doc-1"})
  assert event["evidence"] == {
    "direction": "out",
    "document_id": "doc-1",
    "inbox_item_id": "in-1",
    "link_basis": "agent_proposed_human_approved",
    "link_evidence": {"pending_operation_id": "op-1"},
  }
  assert event["pendingOperationId"] == "op-1"
  assert bank_line_booking_business_event(row(document_id="doc-tx"))["evidence"]["document_id"] == "doc-tx"


def test_an_inbox_item_booked_without_a_bank_line_names_itself_and_no_amount() -> None:
  assert inbox_item_booking_business_event("in-1", "2026-04-01", {"link_basis": CREATED, "document_id": "doc-1", "inbox_item_id": "other"}) == {
    "kind": "purchase.document_booked",
    "category": None,
    "occurredOn": "2026-04-01",
    "subject": {"type": "inbox_item", "id": "in-1"},
    "taxAmounts": [],
    "evidence": {"document_id": "doc-1", "inbox_item_id": "in-1", "link_basis": "user_created"},
    "pendingOperationId": None,
    "mappingVersion": None,
    "jurisdiction": "SE",
  }


def test_a_storno_names_the_record_whose_booking_is_reversed() -> None:
  assert own_rows_storno_business_event("inbox_item", "in-1", "2026-04-02", CREATED) == {
    "kind": "ledger.storno",
    "occurredOn": "2026-04-02",
    "subject": {"type": "inbox_item", "id": "in-1"},
    "evidence": {"link_basis": "user_created"},
    "pendingOperationId": None,
    "jurisdiction": "SE",
  }
  storno = bank_line_storno_business_event("tx-1", "2026-04-02", APPROVED)
  assert (storno["subject"], storno["pendingOperationId"]) == ({"type": "transaction", "id": "tx-1"}, "op-1")
