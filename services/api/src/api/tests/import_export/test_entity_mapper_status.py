"""Port of src/extensions/general/arcim-migration/lib/__tests__/entity-mapper-status.test.ts: the status, the paid and
remaining amounts and the paid date of an imported invoice."""

from decimal import Decimal
from typing import Any

import pytest
from api.migration_providers.entity_mapper import map_sales_invoice, map_supplier_invoice
from api.tests.import_export.provider_dtos import provider_dto

LIFECYCLES = ("draft", "sent", "booked", "paid", "overdue", "cancelled", "credited")


def _dto(status: str, paid: bool, balance: float, total: float, last_payment_date: str | None, source: str | None, type_code: str | None) -> dict[str, Any]:
  def money(value: float) -> dict[str, Any]:
    return {"value": value, "currencyCode": "SEK"}

  return {
    "id": "inv-1",
    "invoiceNumber": "F-100",
    "issueDate": "2026-01-10",
    "dueDate": "2026-02-10",
    "invoiceTypeCode": type_code,
    "currencyCode": "SEK",
    "status": status,
    "lines": [],
    "legalMonetaryTotal": {"lineExtensionAmount": money(total), "payableAmount": money(total)},
    "paymentStatus": {"paid": paid, "balance": money(balance), "lastPaymentDate": last_payment_date, "source": source},
  }


def _supplier(
  status: str, *, paid: bool = False, balance: float = 1000, total: float = 1000, dated: str | None = None, source: str | None = None, credit: bool = False
) -> dict[str, Any]:
  dto = _dto(status, paid, balance, total, dated, source, "381" if credit else None)
  dto["lines"] = [{"id": "1", "description": "Tjänst", "lineExtensionAmount": {"value": total, "currencyCode": "SEK"}, "taxPercent": 25}]
  return map_supplier_invoice(dto, "user-1", "company-1", "supplier-1").invoice


def _sales(
  status: str, *, paid: bool = False, balance: float = 1000, total: float = 1000, dated: str | None = None, source: str | None = None, credit: bool = False
) -> dict[str, Any]:
  return map_sales_invoice(_dto(status, paid, balance, total, dated, source, "381" if credit else None), "user-1", "company-1", "customer-1").invoice


def _settled(row: dict[str, Any]) -> tuple[Any, Any, Any, Any]:
  return row["status"], row["paid_amount"], row["remaining_amount"], row["paid_at"]


class TestSupplierStatusAndPaidConsistency:
  def test_an_unpaid_booked_invoice_is_registered_with_full_remaining(self) -> None:
    assert _settled(_supplier("booked")) == ("registered", 0, 1000, None)

  def test_a_booked_but_paid_invoice_flips_to_paid(self) -> None:
    assert _settled(_supplier("booked", paid=True, balance=0, dated="2026-02-05")) == ("paid", 1000, 0, "2026-02-05")

  def test_a_near_zero_residual_balance_resolves_to_paid(self) -> None:
    assert _settled(_supplier("booked", balance=0.004)) == ("paid", 1000, 0, None)

  def test_a_partially_paid_invoice(self) -> None:
    """No provider date: it is unknown, not the issue date."""
    assert _settled(_supplier("booked", balance=300)) == ("partially_paid", 700, 300, None)

  def test_a_partial_payment_carries_no_paid_date(self) -> None:
    row = _supplier("booked", balance=300, dated="2026-02-05")
    assert (row["status"], row["paid_at"]) == ("partially_paid", None)

  def test_a_credit_note_with_zero_balance_stays_credited(self) -> None:
    row = _supplier("credited", paid=True, balance=0, credit=True)
    assert (row["status"], row["is_credit_note"]) == ("credited", True)

  def test_a_credit_note_is_forced_to_credited(self) -> None:
    for status in ("booked", "paid", "sent", "draft"):
      row = _supplier(status, paid=True, balance=0, credit=True)
      assert (row["status"], row["is_credit_note"], row["paid_at"]) == ("credited", True, None), status

  def test_overdue_is_preserved_when_nothing_is_paid(self) -> None:
    row = _supplier("overdue")
    assert (row["status"], row["remaining_amount"]) == ("overdue", 1000)

  def test_never_emits_a_status_outside_the_check_allow_list(self) -> None:
    allowed = {"registered", "approved", "paid", "partially_paid", "overdue", "disputed", "credited", "reversed"}
    emitted = {_supplier(status, paid=paid, balance=balance)["status"] for status in LIFECYCLES for paid in (True, False) for balance in (0, 250, 1000)}
    assert emitted <= allowed


class TestAnExplicitUnpaidEnumIsNeverOverriddenByAZeroBalance:
  def test_balance_0_lands_as_registered_and_open(self) -> None:
    assert _settled(_supplier("booked", balance=0, source="enum")) == ("registered", 0, 1000, None)

  def test_keeps_overdue_when_the_lifecycle_says_so(self) -> None:
    assert _settled(_supplier("overdue", balance=0, source="enum")) == ("overdue", 0, 1000, None)

  def test_a_positive_balance_is_kept_as_the_open_amount(self) -> None:
    assert _settled(_supplier("booked", balance=300, source="enum"))[:3] == ("partially_paid", 700, 300)

  def test_paid_from_the_enum_is_settled_whatever_the_balance_says(self) -> None:
    assert _settled(_supplier("booked", paid=True, balance=1000, source="enum"))[:3] == ("paid", 1000, 0)

  def test_a_balance_derived_flag_keeps_the_drift_rule(self) -> None:
    for source in ("balance", None):
      row = _supplier("booked", balance=0, source=source)
      assert (row["status"], row["remaining_amount"]) == ("paid", 0), source

  def test_the_customer_side_applies_the_same_rule(self) -> None:
    assert _settled(_sales("booked", balance=0, source="enum")) == ("sent", 0, 1000, None)


class TestAPartPaidOpenSalesInvoice:
  @pytest.mark.parametrize("status", ["sent", "booked", "overdue"])
  def test_is_partially_paid_with_no_paid_date(self, status: str) -> None:
    assert _settled(_sales(status, balance=300, dated="2026-02-05")) == ("partially_paid", 700, 300, None)

  def test_the_same_from_an_enum_flag_beside_a_positive_balance(self) -> None:
    assert _settled(_sales("overdue", balance=0.5, source="enum"))[:3] == ("partially_paid", Decimal("999.5"), Decimal("0.5"))

  def test_a_fully_paid_invoice_stays_paid(self) -> None:
    row = _sales("paid", paid=True, balance=0, dated="2026-02-05")
    assert (row["status"], row["paid_at"]) == ("paid", "2026-02-05")

  def test_an_unpaid_invoice_keeps_its_lifecycle_status(self) -> None:
    assert (_sales("sent")["status"], _sales("overdue")["status"]) == ("sent", "overdue")

  def test_an_unissued_or_cancelled_invoice_is_never_partially_paid(self) -> None:
    assert (_sales("draft")["status"], _sales("cancelled", balance=300)["status"]) == ("draft", "cancelled")

  def test_a_credit_note_is_never_partially_paid(self) -> None:
    row = _sales("sent", balance=300, credit=True)
    assert (row["status"], row["paid_amount"], row["paid_at"]) == ("credited", 0, None)


class TestASupplierKreditfakturaCarriesNoPayableAmounts:
  def test_one_the_provider_reports_as_unpaid(self) -> None:
    row = _supplier("booked", balance=5905, total=5905, credit=True)
    assert _settled(row) == ("credited", 0, 0, None)
    assert row["is_credit_note"] is True

  def test_one_the_provider_reports_as_paid(self) -> None:
    assert _settled(_supplier("paid", paid=True, balance=0, total=5905, dated="2026-02-01", credit=True)) == ("credited", 0, 0, None)


class TestAZeroTotalIsAnAmountLessRecord:
  def test_total_0_with_balance_0_is_not_paid(self) -> None:
    assert _settled(_supplier("booked", balance=0, total=0)) == ("registered", 0, 0, None)

  def test_an_explicit_paid_flag_on_a_zero_total_is_honoured(self) -> None:
    assert _supplier("booked", paid=True, balance=0, total=0, dated="2026-02-05")["status"] == "paid"

  def test_a_real_total_with_balance_0_is_unaffected(self) -> None:
    assert _settled(_supplier("booked", balance=0))[:3] == ("paid", 1000, 0)


class TestPaidAtIsTheProviderDateOrNone:
  """#2719: never the issue date."""

  def test_customer_invoice_paid_with_no_provider_date(self) -> None:
    assert _settled(_sales("paid", paid=True, balance=0)) == ("paid", 1000, 0, None)

  def test_customer_invoice_provider_date_passes_through(self) -> None:
    row = _sales("paid", paid=True, balance=0, dated="2026-02-05")
    assert (row["status"], row["paid_at"]) == ("paid", "2026-02-05")

  def test_an_unpaid_customer_invoice_never_carries_a_date(self) -> None:
    row = _sales("sent", dated="2026-02-05")
    assert (row["status"], row["paid_at"]) == ("sent", None)

  def test_supplier_invoice_paid_with_no_provider_date(self) -> None:
    assert _settled(_supplier("paid", paid=True, balance=0)) == ("paid", 1000, 0, None)

  def test_supplier_invoice_provider_date_passes_through(self) -> None:
    row = _supplier("paid", paid=True, balance=0, dated="2026-02-05")
    assert (row["status"], row["paid_at"]) == ("paid", "2026-02-05")

  def test_never_writes_the_issue_date_as_a_payment_date(self) -> None:
    for row in (_sales("paid", paid=True, balance=0), _supplier("paid", paid=True, balance=0)):
      assert row["invoice_date"] == "2026-01-10"
      assert row["paid_at"] != row["invoice_date"]


def test_an_unissued_fortnox_draft_lands_as_a_draft_with_nothing_paid() -> None:
  mapped = map_sales_invoice(provider_dto("fortnox_draft"), "user-1", "company-1", "customer-1")
  assert _settled(mapped.invoice) == ("draft", 0, 1250, None)
  assert (mapped.invoice["vat_rate"], mapped.invoice["vat_amount"]) == (25, 250)
  assert [(i["sort_order"], i["description"], i["vat_amount"]) for i in mapped.items] == [(1, "Konsulttimmar", 200), (2, "Resa", 50)]
