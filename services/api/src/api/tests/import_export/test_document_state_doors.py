"""Port of src/lib/providers/__tests__/document-state-doors.test.ts (10 cases). The same document through
every mapper: each door reads what a document IS through document_state, so the provider's fields decide the facts and one
rule decides the answer. Wire-shaped payloads, one per provider."""

from collections.abc import Callable
from typing import Any

import pytest
from api.migration_providers.bjornlunden_mapper import map_bl_to_sales_invoice as bl_sales
from api.migration_providers.bjornlunden_mapper import map_bl_to_supplier_invoice as bl_supplier
from api.migration_providers.bokio_mapper import map_bokio_to_credit_note as bokio_credit_note
from api.migration_providers.bokio_mapper import map_bokio_to_sales_invoice as bokio_sales
from api.migration_providers.bokio_mapper import map_bokio_to_supplier_invoice as bokio_supplier
from api.migration_providers.briox_mapper import map_briox_to_sales_invoice as briox_sales
from api.migration_providers.briox_mapper import map_briox_to_supplier_invoice as briox_supplier
from api.migration_providers.fortnox_mapper import map_fortnox_to_sales_invoice as fortnox_sales
from api.migration_providers.fortnox_mapper import map_fortnox_to_supplier_invoice as fortnox_supplier
from api.migration_providers.visma_mapper import map_visma_to_sales_invoice as visma_sales
from api.migration_providers.visma_mapper import map_visma_to_supplier_invoice as visma_supplier
from api.migration_providers.wint_mapper import map_wint_to_sales_invoice as wint_sales

type Mapper = Callable[[dict[str, Any]], dict[str, Any]]
type Door = tuple[Mapper, dict[str, Any]]

DATE = "2026-01-01"
UNSENT = {"Sent": False, "Booked": False}


def fortnox(total: int, **raw: Any) -> dict[str, Any]:
  return {"DocumentNumber": 1, "InvoiceDate": DATE, "Total": total, **raw}


def wint(total: int, **raw: Any) -> dict[str, Any]:
  return {"Id": 1, "PostingDate": DATE, "TotalAmount": total, **raw}


def briox(total: int, **raw: Any) -> dict[str, Any]:
  return {"id": 1, "invoice_date": DATE, "total_amount": total, **raw}


def bl(total: int, **raw: Any) -> dict[str, Any]:
  return {"entityId": 1, "invoiceNumber": 1, "invoiceDate": DATE, "amountInLocalCurrency": total, **raw}


def bokio(total: int, **raw: Any) -> dict[str, Any]:
  return {"id": "a", "totalAmount": total, **raw}


def visma(total: int, **raw: Any) -> dict[str, Any]:
  return {"Id": 1, "InvoiceDate": DATE, "TotalAmount": total, **raw}


def doors(*cases: Door) -> pytest.MarkDecorator:
  return pytest.mark.parametrize(("door", "raw"), cases, ids=[door.__name__.removeprefix("map_") for door, _ in cases])


class TestAnUnissuedDocument:
  @doors(
    (fortnox_sales, fortnox(1000, Balance=0, **UNSENT)),
    (wint_sales, wint(1000, LeftToPay=0, Status="NotSent")),
    (briox_sales, briox(1000, balance=0, status="draft")),
    (briox_supplier, briox(1000, balance=0, status="draft")),
    (bl_sales, bl(1000, amountPaidInLocalCurrency=1000, preliminary=True)),
    (bl_supplier, bl(1000, amountPaidInLocalCurrency=1000, preliminary=True)),
    (bokio_sales, bokio(1000, invoiceDate=DATE, paidAmount=1000, status="draft")),
    (visma_supplier, visma(1000, RemainingAmount=0, Status=0)),
  )
  def test_is_a_draft_that_owes_its_whole_total_whatever_its_balance_says(self, door: Mapper, raw: dict[str, Any]) -> None:
    dto = door(raw)
    assert (dto["status"], dto["paymentStatus"]["paid"], dto["paymentStatus"]["balance"]["value"]) == ("draft", False, 1000)

  @doors(
    (fortnox_sales, fortnox(-100, **UNSENT)),
    (wint_sales, wint(-100, SerialNumber=5, Status="NotSent")),
    (bl_sales, bl(-100, preliminary=True)),
    (bl_supplier, bl(-100, preliminary=True)),
    (bokio_credit_note, {"id": "a", "creditDate": DATE, "totalAmount": 100, "status": "draft"}),
    (briox_sales, briox(-100, status="draft")),
    (briox_supplier, briox(-100, status="draft")),
    (visma_supplier, visma(-100, InvoiceNumber=1, Status=0)),
  )
  def test_an_unissued_credit_note_is_a_credit_note_and_stays_a_draft(self, door: Mapper, raw: dict[str, Any]) -> None:
    dto = door(raw)
    assert (dto["invoiceTypeCode"], dto["status"]) == ("381", "draft")

  @doors(
    (fortnox_sales, fortnox(1000, FullyPaid=True, **UNSENT)),
    (wint_sales, wint(1000, Status="NotSent", PaymentState="Paid")),
    (briox_sales, briox(1000, status="draft", fully_paid=True)),
    (bl_sales, bl(1000, preliminary=True, paid=True)),
    # By its status code.
    (bl_supplier, bl(1000, preliminary=True, status=[2])),
    (visma_supplier, visma(1000, Status=0, PaymentStatus=6)),
  )
  def test_a_stated_payment_is_no_balance_it_says_the_document_went_out(self, door: Mapper, raw: dict[str, Any]) -> None:
    dto = door(raw)
    assert (dto["status"], dto["paymentStatus"]["paid"]) == ("paid", True)

  @doors(
    (wint_sales, wint(1000, LeftToPay=250, Status="NotSent", PaymentState="PartiallyPaid")),
    (bl_supplier, bl(1000, amountPaidInLocalCurrency=750, preliminary=True, status=[3])),
    (visma_supplier, visma(1000, RemainingAmount=250, Status=0, PaymentStatus=5)),
  )
  def test_a_stated_part_payment_says_so_too_and_its_money_stays(self, door: Mapper, raw: dict[str, Any]) -> None:
    dto = door(raw)
    assert dto["status"] != "draft"
    assert dto["paymentStatus"]["balance"]["value"] == 250

  def test_a_stated_payment_on_no_amount_says_nothing(self) -> None:
    """Fortnox flags a 0 kr draft (crm#1245)."""
    assert fortnox_sales({"DocumentNumber": 1, "Total": 0, "Balance": 0, **UNSENT, "FullyPaid": True})["status"] == "draft"

  def test_a_wint_invoice_credited_since_was_issued_whatever_its_send_status_says(self) -> None:
    assert wint_sales({"Id": 1, "TotalAmount": 1000, "Status": "NotSent", "CreditStatus": "Credited"})["status"] == "credited"

  def test_only_a_stated_briox_draft_with_nothing_saying_it_went_out_is_unissued(self) -> None:
    assert briox_sales(briox(1000, balance=1000, status="draft", booked=True))["status"] == "booked"
    assert briox_sales(briox(1000, balance=1000, status="draft", sent=True))["status"] == "sent"


@doors(
  (fortnox_sales, {"DocumentNumber": 1, "Total": -100}),
  (fortnox_supplier, {"GivenNumber": 1, "Total": -100}),
  (briox_sales, {"id": 1, "total_amount": -100}),
  (briox_supplier, {"id": 1, "total_amount": -100}),
  (bl_sales, {"entityId": 1, "amountInLocalCurrency": -100}),
  (bl_supplier, {"entityId": 1, "amountInLocalCurrency": -100}),
  (wint_sales, {"Id": 1, "TotalAmount": -100}),
  (visma_sales, {"Id": 1, "TotalAmount": -100, "PaymentStatus": 1}),
  (visma_supplier, {"Id": 1, "TotalAmount": -100}),
  (bokio_sales, bokio(-100, status="published")),
  (bokio_supplier, bokio(-100)),
)
def test_a_negative_total_is_a_credit_note_with_no_provider_flag(door: Mapper, raw: dict[str, Any]) -> None:
  dto = door(raw)
  assert (dto["invoiceTypeCode"], dto["status"]) == ("381", "credited")


@doors(
  # Unsent too.
  (fortnox_sales, {"DocumentNumber": 1, "Total": -100, "Balance": 0, **UNSENT, "Cancelled": True}),
  # The list form spells it Cancel, the detail form Cancelled.
  (fortnox_supplier, {"GivenNumber": 1, "Total": 1000, "Balance": 0, "Cancel": True}),
  (fortnox_supplier, {"GivenNumber": 1, "Total": 1000, "Balance": 0, "Cancelled": True}),
  (wint_sales, {"Id": 1, "TotalAmount": -100, "Status": "Cancelled"}),
  (briox_sales, {"id": 1, "total_amount": -100, "status": "cancelled"}),
  # Preliminary too.
  (bl_sales, {"entityId": 1, "amountInLocalCurrency": -100, "status": [5], "preliminary": True}),
  (bl_supplier, {"entityId": 1, "amountInLocalCurrency": -100, "status": [6]}),
  # A plain status string.
  (bl_sales, {"entityId": 1, "amountInLocalCurrency": 1000, "paid": True, "status": "cancelled"}),
  (visma_sales, {"Id": 1, "TotalAmount": -100, "IsCancelled": True}),
  (visma_supplier, {"Id": 1, "TotalAmount": -100, "Status": 2}),
  (bokio_sales, bokio(-100, status="cancelled")),
)
def test_a_voided_document_stays_cancelled_ahead_of_draft_and_credit(door: Mapper, raw: dict[str, Any]) -> None:
  assert door(raw)["status"] == "cancelled"


@doors(
  (bokio_sales, bokio(1000, paidAmount=0, status="credited")),
  (wint_sales, {"Id": 1, "TotalAmount": 1000, "CreditStatus": "Credited"}),
  (briox_sales, {"id": 1, "total_amount": 1000, "status": "credited"}),
)
def test_a_status_that_describes_the_original_keeps_it_an_invoice(door: Mapper, raw: dict[str, Any]) -> None:
  dto = door(raw)
  assert (dto["status"], dto.get("invoiceTypeCode")) == ("credited", None)
