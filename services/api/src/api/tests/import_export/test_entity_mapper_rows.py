"""Port of the row suites of src/extensions/general/arcim-migration/lib/__tests__/: entity-mapper-bokio-rows,
-counter-rows, -row-accounts and -invoice-numbers. A provider's DTO is what Accounted's own mapper made of the payload
(provider_dtos); what a kontantmetod payment books for a mapped invoice is built by the real cash builder."""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.supplier_invoice_entries import build_supplier_invoice_cash_lines
from api.migration_providers.entity_mapper import MappedInvoice, map_sales_invoice, map_supplier_invoice
from api.tests.fixtures.accounted_rows import make_supplier_invoice
from api.tests.import_export.provider_dtos import provider_dto


def D(value: str) -> Decimal:
  return Decimal(value)


def _sales(wire: str) -> MappedInvoice:
  return map_sales_invoice(provider_dto(wire), "user-1", "company-1", "customer-1")


def _supplier(wire: str) -> MappedInvoice:
  return map_supplier_invoice(provider_dto(wire), "user-1", "company-1", "supplier-1")


# ── entity-mapper-bokio-rows.test.ts ──────────────────────────────────────────────────────────────────────────────

BOKIO_ROWS = [
  (1, "Consultancy services", "product"),
  (2, "Hotel", "product"),
  (3, "Conference: two nights", "text"),
  (4, "Cables", "product"),
  (5, "Delivered on site", "text"),
]


class TestBokioSalesInvoiceRows:
  @pytest.mark.parametrize(
    "wire",
    [
      pytest.param("bokio_invoice", id="each description line right after its sales line"),
      # crm#1190: a row moved to the top in Bokio keeps a later id than the rows below it.
      pytest.param("bokio_moved_line", id="the served order, never sorted by id"),
      # crm#1190: the same endpoint also served the lines in strictly descending id.
      pytest.param("bokio_descending", id="strictly descending ids in the printed order"),
    ],
  )
  def test_writes_the_rows_in_bokios_order(self, wire: str) -> None:
    assert [(i["sort_order"], i["description"], i["line_type"]) for i in _sales(wire).items] == BOKIO_ROWS

  def test_maps_units(self) -> None:
    assert [i["unit"] for i in _sales("bokio_invoice").items if i["line_type"] == "product"] == ["tim", "", "st"]

  def test_keeps_the_amounts_and_the_header_vat_split(self) -> None:
    mapped = _sales("bokio_invoice")
    header = [mapped.invoice[column] for column in ("invoice_number", "subtotal", "vat_amount", "total", "vat_rate")]
    assert header == ["7", 1560, 390, 1950, 25]
    amounts = [(i["line_type"], i["line_total"], i["vat_amount"]) for i in mapped.items]
    assert amounts == [("product", 1000, 250), ("product", 400, 100), ("text", 0, 0), ("product", 160, 40), ("text", 0, 0)]

  def test_takes_a_sales_line_bokio_states_as_a_sales_line_even_at_0_kr(self) -> None:
    mapped = _sales("bokio_free_line")
    free = mapped.items[1]
    assert (free["line_type"], free["description"], free["line_total"], free["vat_amount"]) == ("product", "Free setup", 0, 0)
    assert mapped.invoice["vat_rate"] == 25

  @pytest.mark.parametrize("status", ["draft", "cancelled"])
  def test_imports_an_unnumbered_document_with_no_invoice_number(self, status: str) -> None:
    row = _sales(f"bokio_{status}").invoice
    assert (row["status"], row["invoice_number"]) == (status, None)


@pytest.mark.parametrize(("stated", "unit"), [(None, "st"), ("tim", "tim"), ("", "")])
def test_defaults_to_st_only_when_the_source_states_no_unit(stated: str | None, unit: str) -> None:
  line = {"id": "1", "description": "Work", "quantity": 1, "unitCode": stated, "lineExtensionAmount": {"value": 100}, "taxPercent": 25}
  dto = _invoice("1", total=125, net=100) | {"lines": [line], "taxTotal": {"taxAmount": {"value": 25}}}
  assert map_sales_invoice(dto, "user-1", "company-1", "customer-1").items[0]["unit"] == unit


# ── entity-mapper-counter-rows.test.ts ────────────────────────────────────────────────────────────────────────────


def _rows(mapped: MappedInvoice) -> list[tuple[Any, ...]]:
  return [(i["account_number"], i["line_total"], i["vat_rate"], i["vat_amount"]) for i in mapped.items]


def _cash_payment(mapped: MappedInvoice, payment_account: str = "1930") -> list[tuple[str, Any, Any]]:
  """What a kontantmetod payment from the bank books for the mapped invoice."""
  invoice = make_supplier_invoice(**mapped.invoice)
  unset = {"supplier_invoice_id": invoice["id"], "created_at": "2026-06-01T00:00:00Z", "vat_code": None, "reverse_charge_rate": None}
  items = [{"id": f"item-{i + 1}", **unset, **row} for i, row in enumerate(mapped.items)]
  options = {"paymentAccount": payment_account, "settledBankSek": invoice["total"]}
  lines = build_supplier_invoice_cash_lines(invoice, items, "swedish_business", options)["lines"]
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in lines if line["debit_amount"] or line["credit_amount"]]


REVERSE_CHARGE_ROWS = [("5420", 1840, 0, 0), ("2645", 460, 0, 0), ("2614", -460, 0, 0)]
REVERSE_CHARGE_PAYMENT = [("5420", 1840, 0), ("2645", 460, 0), ("2614", 0, 460), ("1930", 0, 1840)]


class TestTheVoucherLegsOfAProviderSupplierInvoice:
  def test_visma_drops_the_2440_row_and_the_payment_credits_the_bank_once(self) -> None:
    mapped = _supplier("visma_payable")
    assert _rows(mapped) == [("6530", 1000, 0, 0), ("2641", 250, 0, 0)]
    assert mapped.rows_mismatch is False
    # The header is what it was: no VAT total in the payload, so gross as net.
    assert [mapped.invoice[column] for column in ("total", "subtotal", "vat_amount")] == [1250, 1250, 0]
    assert _cash_payment(mapped, "1950") == [("6530", 1000, 0), ("2641", 250, 0), ("1950", 0, 1250)]

  def test_fortnox_drops_the_signed_2440_row(self) -> None:
    mapped = _supplier("fortnox_payable")
    assert _rows(mapped) == [("2640", 250, 0, 0), ("6540", 1000, 0, 0)]
    assert _cash_payment(mapped) == [("2640", 250, 0), ("6540", 1000, 0), ("1930", 0, 1250)]

  def test_a_pension_invoice_keeps_its_sarskild_loneskatt_pair_on_both_sides(self) -> None:
    mapped = _supplier("visma_pension")
    assert _rows(mapped) == [("7410", 5000, 0, 0), ("7533", 1213, 0, 0), ("2514", -1213, 0, 0)]
    assert not any("apply_slp" in item for item in mapped.items)
    assert _cash_payment(mapped) == [("7410", 5000, 0), ("7533", 1213, 0), ("2514", 0, 1213), ("1930", 0, 5000)]

  def test_a_reverse_charge_purchase_keeps_the_sources_fiktiv_moms_pair(self) -> None:
    mapped = _supplier("fortnox_reverse_charge")
    assert _rows(mapped) == REVERSE_CHARGE_ROWS
    assert _cash_payment(mapped) == REVERSE_CHARGE_PAYMENT

  def test_keeps_an_oresavrundning_credit_a_credit(self) -> None:
    mapped = _supplier("visma_ore_rounding")
    assert _rows(mapped) == [("4000", D("719.52"), 0, 0), ("2641", D("179.88"), 0, 0), ("3740", D("-0.40"), 0, 0)]
    assert mapped.rows_mismatch is False

  def test_stores_no_rows_and_says_so_when_they_do_not_add_up_to_the_invoice(self) -> None:
    """The cost row is missing: what is left is 250 kr of a 1 250 kr invoice."""
    mapped = _supplier("fortnox_missing_cost")
    assert (mapped.items, mapped.rows_mismatch) == ([], True)
    assert (mapped.invoice["total"], mapped.invoice["remaining_amount"]) == (1250, 1250)

  def test_says_so_when_the_payable_was_the_only_row(self) -> None:
    mapped = _supplier("fortnox_only_payable")
    assert (mapped.items, mapped.rows_mismatch) == ([], True)

  def test_keeps_a_reverse_charge_pair_when_the_provider_states_0_kr_of_vat(self) -> None:
    mapped = _supplier("visma_zero_vat")
    assert mapped.rows_mismatch is False
    assert _rows(mapped) == REVERSE_CHARGE_ROWS
    assert _cash_payment(mapped) == REVERSE_CHARGE_PAYMENT

  def test_holds_rows_to_the_invoice_even_when_no_vat_was_established(self) -> None:
    """A true invoice line priced net beside a header that states no VAT: 1 000 kr of rows for a 1 250 kr payable."""
    mapped = _supplier("fortnox_net_priced")
    assert (mapped.vat_unresolved, mapped.rows_mismatch, mapped.items) == (True, True, [])

  def test_drops_the_vat_row_as_well_when_the_provider_states_the_vat_elsewhere(self) -> None:
    mapped = _supplier("visma_stated_vat")
    assert [mapped.invoice[column] for column in ("subtotal", "vat_amount", "total")] == [1000, 250, 1250]
    assert _rows(mapped) == [("6530", 1000, D("0.25"), 250)]
    assert _cash_payment(mapped) == [("6530", 1000, 0), ("2641", 250, 0), ("1930", 0, 1250)]

  def test_leaves_an_ordinary_invoice_line_untouched(self) -> None:
    mapped = _supplier("fortnox_ordinary")
    assert mapped.rows_mismatch is False
    assert _rows(mapped) == [("5410", 1000, D("0.25"), 250)]
    assert [mapped.items[0][column] for column in ("description", "quantity", "unit_price")] == ["Kontorsstolar", 2, 500]

  def test_a_kreditfaktura_stores_its_own_rows_in_magnitudes_the_payable_dropped(self) -> None:
    mapped = _supplier("visma_credit_rows")
    assert (mapped.invoice["is_credit_note"], mapped.invoice["total"]) == (True, 1250)
    assert _rows(mapped) == [("4010", 1000, 0, 0), ("2641", 250, 0, 0)]
    assert mapped.rows_mismatch is False


# ── entity-mapper-row-accounts.test.ts ────────────────────────────────────────────────────────────────────────────


class TestARowIsNeverGivenAGuessedAccount:
  def test_imports_a_bokio_invoice_whose_lines_name_no_account_as_a_header(self) -> None:
    dto = provider_dto("bokio_unaccounted")
    # Complete preview lines, so the rows are not withheld for their VAT: only the missing account stops them.
    assert dto["supplierEvidence"]["itemsComplete"] is True
    assert dto["lines"][0].get("accountNumber") is None

    mapped = map_supplier_invoice(dto, "user-1", "company-1", "supplier-1")
    # Not a mismatch: the job worker keeps a row-less Bokio invoice instead of refusing it.
    assert (mapped.items, mapped.rows_unaccounted, mapped.rows_mismatch) == ([], True, False)
    assert [mapped.invoice[column] for column in ("subtotal", "vat_amount", "total")] == [1000, 250, 1250]

  def test_drops_the_whole_row_set_when_one_row_names_no_account(self) -> None:
    mapped = _supplier("fortnox_one_unaccounted")
    assert (mapped.items, mapped.rows_unaccounted, mapped.rows_mismatch) == ([], True, False)
    assert mapped.invoice["total"] == 1250

  def test_keeps_a_row_set_in_which_every_row_names_its_account(self) -> None:
    mapped = _supplier("fortnox_accounted")
    assert [i["account_number"] for i in mapped.items] == ["6540", "2640"]
    assert mapped.rows_unaccounted is False

  def test_reports_a_row_set_that_does_not_add_up_as_a_mismatch(self) -> None:
    mapped = _supplier("fortnox_unaccounted_mismatch")
    assert (mapped.items, mapped.rows_mismatch, mapped.rows_unaccounted) == ([], True, False)


# ── entity-mapper-invoice-numbers.test.ts ─────────────────────────────────────────────────────────────────────────


def _invoice(number: str = "F-100", *, paid: bool = False, balance: float | None = None, total: float = 1000, net: float | None = None) -> dict[str, Any]:
  return {
    "id": "inv-1",
    "invoiceNumber": number,
    "issueDate": "2026-01-10",
    "dueDate": "2026-02-10",
    "currencyCode": "SEK",
    "status": "sent",
    "lines": [],
    "legalMonetaryTotal": {"lineExtensionAmount": {"value": total if net is None else net}, "payableAmount": {"value": total}},
    "paymentStatus": {"paid": paid, "balance": {"value": total if balance is None else balance}},
  }


def _sales_row(**over: Any) -> dict[str, Any]:
  return map_sales_invoice(_invoice(**over), "u", "c", "cust").invoice


def _supplier_number(number: str) -> str | None:
  return map_supplier_invoice(_invoice(number), "u", "c", "sup").invoice["supplier_invoice_number"]


class TestInvoiceNumberNulling:
  """'' would collide on the unique indexes over the number, where NULLs are distinct."""

  def test_sales_invoice(self) -> None:
    assert _sales_row(number="")["invoice_number"] is None
    assert _sales_row(number="F-7")["invoice_number"] == "F-7"

  def test_supplier_invoice(self) -> None:
    assert (_supplier_number(""), _supplier_number("LF-9")) == (None, "LF-9")

  def test_a_whitespace_only_supplier_number_is_none_a_real_one_keeps_its_exact_characters(self) -> None:
    """crm#1039: supplier_invoices_number_not_blank refuses a value with no visible character."""
    assert (_supplier_number("  \t"), _supplier_number(" LF-9 ")) == (None, " LF-9 ")


@pytest.mark.parametrize(
  ("paid", "balance", "paid_amount", "remaining"),
  [
    pytest.param(False, 1000, 0, 1000, id="open"),
    pytest.param(False, 250.5, D("749.5"), D("250.5"), id="part-paid mirrors the provider balance"),
    pytest.param(True, 0, 1000, 0, id="paid"),
    pytest.param(False, -3, 1000, 0, id="a negative balance never yields a negative remaining"),
  ],
)
def test_sales_invoice_remaining_amount(paid: bool, balance: float, paid_amount: Any, remaining: Any) -> None:
  row = _sales_row(paid=paid, balance=balance)
  assert (row["paid_amount"], row["remaining_amount"]) == (paid_amount, remaining)
