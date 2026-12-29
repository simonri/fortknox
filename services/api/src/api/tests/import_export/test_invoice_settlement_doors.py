"""Port of src/extensions/general/arcim-migration/lib/__tests__/invoice-settlement-doors.test.ts: one reading of paid, part
paid and open on both registers. The same provider answer through the sales and the supplier door gives the same amounts,
and a row's status never contradicts them. The provider mappers' half is recorded from Accounted (provider_dtos)."""

from typing import Any

import pytest
from api.migration_providers.entity_mapper import map_sales_invoice, map_supplier_invoice
from api.tests.import_export.provider_dtos import provider_dto

PARTY = {"name": "Part AB", "identifications": []}


def dto(status: str, *, paid: bool, balance: float, source: str | None = None, last: str | None = None) -> dict[str, Any]:
  def sek(value: float) -> dict[str, Any]:
    return {"value": value, "currencyCode": "SEK"}

  return {
    "id": "1",
    "invoiceNumber": "100",
    "issueDate": "2026-01-10",
    "dueDate": "2026-02-10",
    "currencyCode": "SEK",
    "status": status,
    "supplier": PARTY,
    "customer": PARTY,
    "buyer": PARTY,
    "lines": [],
    "taxTotal": {"taxAmount": sek(200)},
    "legalMonetaryTotal": {"lineExtensionAmount": sek(800), "payableAmount": sek(1000)},
    "paymentStatus": {"paid": paid, "balance": sek(balance)} | ({"source": source} if source else {}) | ({"lastPaymentDate": last} if last else {}),
  }


def sales(answer: dict[str, Any]) -> dict[str, Any]:
  return dict(map_sales_invoice(answer, "u", "c", "cust").invoice)


def supplier(answer: dict[str, Any]) -> dict[str, Any]:
  return dict(map_supplier_invoice(answer, "u", "c", "sup").invoice)


def settled(row: dict[str, Any]) -> tuple[str, Any, Any]:
  return row["status"], row["paid_amount"], row["remaining_amount"]


PAID = ("paid", 1000, 0)


@pytest.mark.parametrize(
  "answer",
  [
    pytest.param(dto("booked", paid=False, balance=0), id="nothing left, no enum"),
    pytest.param(dto("sent", paid=False, balance=0.004), id="a residual öre"),
    pytest.param(dto("booked", paid=True, balance=0, last="2026-02-05"), id="paid flag beside an open lifecycle"),
    pytest.param(dto("sent", paid=True, balance=1000), id="paid flag whatever the balance"),
    pytest.param(dto("booked", paid=False, balance=300, last="2026-02-05"), id="part paid"),
    pytest.param(dto("paid", paid=False, balance=1000), id="lifecycle paid with the money fields silent"),
    pytest.param(dto("booked", paid=False, balance=0, source="enum"), id="unpaid enum beside a zero balance"),
    pytest.param(dto("booked", paid=False, balance=-200), id="overpaid"),
    pytest.param(dto("booked", paid=False, balance=1200), id="balance above the total"),
    pytest.param(dto("draft", paid=False, balance=1000), id="an unissued document"),
    pytest.param(dto("draft", paid=False, balance=250, last="2026-02-05"), id="a fallback draft with a part payment"),
    pytest.param(dto("cancelled", paid=True, balance=0, last="2026-02-05"), id="a voided document"),
  ],
)
def test_the_sales_and_the_supplier_door_read_one_answer_alike(answer: dict[str, Any]) -> None:
  money = ("paid_amount", "remaining_amount", "paid_at")
  assert [sales(answer)[key] for key in money] == [supplier(answer)[key] for key in money]


class TestARowNeverContradictsItself:
  @pytest.mark.parametrize("door", [sales, supplier])
  def test_nothing_left_on_a_real_total_is_paid(self, door: Any) -> None:
    assert settled(door(dto("booked", paid=False, balance=0))) == PAID

  @pytest.mark.parametrize("door", [sales, supplier])
  def test_paid_in_the_lifecycle_and_nothing_in_the_money_fields_is_paid_in_full(self, door: Any) -> None:
    assert settled(door(dto("paid", paid=False, balance=1000))) == PAID

  def test_a_paid_flag_beside_an_open_lifecycle_moves_a_sales_row_to_paid(self) -> None:
    assert settled(sales(dto("sent", paid=True, balance=0))) == PAID

  def test_an_unissued_document_settled_nothing(self) -> None:
    for row, status in ((sales(provider_dto("doors_bokio_draft")), "draft"), (supplier(dto("draft", paid=False, balance=1000)), "registered")):
      assert settled(row) == (status, 0, 1000)
      assert row["paid_at"] is None

  def test_a_draft_that_is_only_a_mappers_fallback_keeps_its_part_payment(self) -> None:
    fortnox = provider_dto("doors_fortnox_fallback_draft")
    assert fortnox["status"] == "draft"
    for row in (supplier(fortnox), supplier(provider_dto("doors_briox_supplier")), sales(provider_dto("doors_briox_sales"))):
      assert settled(row) == ("partially_paid", 1000, 250)

  def test_bokio_with_an_unknown_status_lets_the_money_decide(self) -> None:
    assert settled(sales(provider_dto("doors_bokio_unknown_status"))) == ("paid", 1250, 0)

  def test_a_voided_document_neither_collected_nor_owes_anything(self) -> None:
    for door, status in ((sales, "cancelled"), (supplier, "credited")):
      row = door(dto("cancelled", paid=False, balance=1000))
      assert settled(row) == (status, 0, 0)
      assert row["paid_at"] is None

  @pytest.mark.parametrize("door", [sales, supplier])
  def test_an_original_the_provider_credited_stays_credited(self, door: Any) -> None:
    assert door(dto("credited", paid=True, balance=0))["status"] == "credited"
    assert door(dto("credited", paid=False, balance=300))["status"] == "credited"

  def test_a_part_payment_carries_no_paid_date(self) -> None:
    for row in (sales(dto("sent", paid=False, balance=300, last="2026-02-05")), supplier(dto("booked", paid=False, balance=300, last="2026-02-05"))):
      assert settled(row) == ("partially_paid", 700, 300)
      assert row["paid_at"] is None


class TestPayloadsWhoseLifecycleSaysPaidAndWhoseMoneyFieldsDoNot:
  def test_bokio_status_paid_with_no_paid_amount(self) -> None:
    answer = provider_dto("doors_bokio_paid")
    assert (answer["paymentStatus"]["paid"], answer["paymentStatus"]["balance"]["value"]) == (True, 0)
    assert settled(sales(answer)) == PAID

  def test_bjorn_lunden_status_code_2_with_no_amounts_on_both_registers(self) -> None:
    for door, name in ((sales, "doors_bl_sales_status"), (supplier, "doors_bl_supplier_status")):
      answer = provider_dto(name)
      assert (answer["paymentStatus"]["paid"], answer["paymentStatus"]["balance"]["value"]) == (True, 0)
      assert settled(door(answer)) == PAID

  def test_bjorn_lunden_the_paid_flag_alone_settles_the_supplier_row_too(self) -> None:
    assert [provider_dto(name)["paymentStatus"]["balance"]["value"] for name in ("doors_bl_sales_flag", "doors_bl_supplier_flag")] == [0, 0]
