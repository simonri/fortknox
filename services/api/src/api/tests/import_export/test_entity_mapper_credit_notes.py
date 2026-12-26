"""Port of src/extensions/general/arcim-migration/lib/__tests__/entity-mapper-credit-notes.test.ts: a migrated
kreditfaktura is an ordinary invoice row with reversed amounts, a supplier one magnitudes beside is_credit_note."""

from decimal import Decimal
from typing import Any

import pytest
from api.migration_providers.entity_mapper import MappedInvoice, map_sales_invoice, map_supplier_invoice
from api.money import round_ore
from api.supplier_invoices.credit_note import build_supplier_credit_note_row, supplier_payable_effect_sek
from api.tests.import_export.provider_dtos import provider_dto

MISSING_REFERENCE = "Referens till ursprungsfakturan saknas"


def _money(value: float | Decimal) -> dict[str, Any]:
  return {"value": value, "currencyCode": "SEK"}


def _line(total: float, percent: float, vat: float, *, account: str | None = None) -> dict[str, Any]:
  """A row of one piece; its quantity carries the sign."""
  priced = {"quantity": -1 if total < 0 else 1, "unitPrice": _money(abs(total)), "lineExtensionAmount": _money(total)}
  return {"id": "1", "accountNumber": account, **priced, "taxPercent": percent, "taxAmount": _money(vat)}


def _dto(
  type_code: str | None = "381",
  *,
  status: str = "credited",
  sign: int = 1,
  net: float = 1000,
  vat: float = 250,
  quantity: float = 2,
  paid: bool = False,
  balance: float | None = None,
  **over: Any,
) -> dict[str, Any]:
  """`sign` is that of the amounts as the provider states them: Visma negates, Bokio does not."""
  gross = (net + vat) * sign
  return {
    "id": "inv-1",
    "invoiceNumber": "KF-100",
    "issueDate": "2026-03-10",
    "dueDate": "2026-04-10",
    "invoiceTypeCode": type_code,
    "currencyCode": "SEK",
    "status": status,
    "lines": [
      {
        "id": "1",
        "description": "Konsulttimmar",
        "quantity": quantity * sign,
        "unitCode": "tim",
        "unitPrice": _money(net / quantity),
        "lineExtensionAmount": _money(net * sign),
        "taxPercent": 25,
        "taxAmount": _money(vat * sign),
        "accountNumber": "4010",
      }
    ],
    "taxTotal": {"taxAmount": _money(vat * sign)},
    "legalMonetaryTotal": {"lineExtensionAmount": _money(net * sign), "payableAmount": _money(gross)},
    "paymentStatus": {"paid": paid, "balance": _money(gross if balance is None else balance)},
    **over,
  }


def _import(dto: dict[str, Any]) -> MappedInvoice:
  return map_sales_invoice(dto, "user-1", "company-1", "customer-1")


def _sales(type_code: str | None = "381", **over: Any) -> MappedInvoice:
  return _import(_dto(type_code, **over))


def _pick(row: dict[str, Any], *columns: str) -> tuple[Any, ...]:
  return tuple(row[column] for column in columns)


def _amounts(mapped: MappedInvoice) -> list[tuple[Any, ...]]:
  return [_pick(item, "quantity", "unit_price", "line_total", "vat_amount") for item in mapped.items]


def _rows_total(mapped: MappedInvoice, column: str) -> Decimal:
  return round_ore(sum((item[column] for item in mapped.items), Decimal(0)))


class TestSalesKreditfaktura:
  def test_writes_a_document_type_the_check_constraint_accepts(self) -> None:
    for type_code in ("381", "380", None):
      assert _sales(type_code).invoice["document_type"] == "invoice", type_code

  def test_reverses_the_header_amounts(self) -> None:
    row = _sales().invoice
    assert _pick(row, "subtotal", "vat_amount", "total") == (-1000, -250, -1250)
    assert _pick(row, "subtotal_sek", "vat_amount_sek", "total_sek") == (-1000, -250, -1250)

  def test_reverses_quantity_line_total_and_vat_per_item_and_keeps_the_unit_price_positive(self) -> None:
    mapped = _sales()
    assert _amounts(mapped) == [(-2, 500, -1000, -250)]
    assert mapped.items[0]["vat_rate"] == 25

  def test_lands_on_the_same_row_whatever_sign_the_provider_states(self) -> None:
    stated, magnitude = _sales(sign=-1), _sales()
    assert stated.invoice == magnitude.invoice
    assert stated.items == magnitude.items

  def test_resolves_the_vat_rate_on_a_credit_note_stated_negatively(self) -> None:
    mapped = _sales(sign=-1)
    assert _pick(mapped.invoice, "vat_rate", "vat_treatment") == (25, "standard_25")
    assert mapped.vat_unresolved is False

  def test_forces_the_terminal_status_whatever_issued_lifecycle_the_provider_sends(self) -> None:
    for status in ("sent", "booked", "paid", "overdue", "credited"):
      assert _sales(status=status, paid=True, balance=0).invoice["status"] == "credited", status

  def test_keeps_a_credit_note_the_source_never_issued_a_draft(self) -> None:
    assert _pick(_sales(status="draft").invoice, "status", "total", "paid_amount") == ("draft", -1250, 0)

  def test_collects_nothing_on_a_credit_note(self) -> None:
    assert _pick(_sales(paid=True, balance=0).invoice, "paid_at", "paid_amount", "remaining_amount") == (None, 0, 0)

  def test_imports_the_credit_note_unlinked_and_reports_it_as_such(self) -> None:
    mapped = _sales()
    assert mapped.credit_note_unlinked is True
    assert "credited_invoice_id" not in mapped.invoice

  def test_writes_the_missing_reference_disclosure_into_notes(self) -> None:
    """ML 17 kap 22-23 §, BFL 5 kap 6-7 §: the gap has to be legible on the record itself."""
    assert MISSING_REFERENCE in _sales().invoice["notes"]

  def test_carries_the_credited_invoice_the_provider_named(self) -> None:
    ref = {"id": "a419cf69-db6f-4de9-992c-b1a60942a443", "invoiceNumber": "IN-2024-001"}
    mapped = _sales(creditedInvoiceRef=ref)
    assert (mapped.credited_invoice_ref, mapped.credit_note_unlinked) == (ref, True)
    assert "credited_invoice_id" not in mapped.invoice

  def test_names_the_credited_invoice_in_notes(self) -> None:
    notes = _sales(creditedInvoiceRef={"id": "a419cf69", "invoiceNumber": "IN-2024-001"}).invoice["notes"]
    assert "Krediterar faktura IN-2024-001" in notes
    assert MISSING_REFERENCE not in notes

  def test_does_not_carry_a_reference_for_an_ordinary_invoice(self) -> None:
    assert _sales(None, status="sent", creditedInvoiceRef={"invoiceNumber": "stray"}).credited_invoice_ref is None

  def test_preserves_the_provider_note_alongside_the_disclosure(self) -> None:
    notes = _sales(note="Kreditering enligt overenskommelse").invoice["notes"]
    assert "Kreditering enligt overenskommelse" in notes
    assert MISSING_REFERENCE in notes

  def test_leaves_an_ordinary_invoice_note_untouched(self) -> None:
    assert _sales(None, note="Tack for din bestallning").invoice["notes"] == "Tack for din bestallning"

  def test_rounds_ore_rather_than_carrying_float_drift(self) -> None:
    mapped = _sales(net=33.33, vat=8.3325, quantity=3)
    assert _pick(mapped.invoice, "subtotal", "vat_amount", "total") == (Decimal("-33.33"), Decimal("-8.33"), Decimal("-41.66"))
    assert _pick(mapped.items[0], "line_total", "vat_amount") == (Decimal("-33.33"), Decimal("-8.33"))

  def test_leaves_an_ordinary_invoice_untouched(self) -> None:
    mapped = _sales("380", status="sent")
    assert _pick(mapped.invoice, "status", "subtotal", "vat_amount", "total", "remaining_amount") == ("sent", 1000, 250, 1250, 1250)
    assert _amounts(mapped) == [(2, 500, 1000, 250)]
    assert mapped.credit_note_unlinked is False

  def test_keeps_a_paid_ordinary_invoice_settled(self) -> None:
    """The fixture names no payment date, so none is written (#2719)."""
    row = _sales(None, status="paid", paid=True, balance=0).invoice
    assert _pick(row, "status", "paid_amount", "remaining_amount", "paid_at") == ("paid", 1250, 0, None)

  def test_keeps_a_credit_note_the_source_voided_cancelled(self) -> None:
    assert _pick(_sales(status="cancelled").invoice, "status", "total", "paid_amount") == ("cancelled", -1250, 0)


class TestAProviderCreditNoteEndToEnd:
  """#2789."""

  def test_fortnox_names_the_invoice_it_credits(self) -> None:
    mapped = _import(provider_dto("fortnox_credit"))
    row = mapped.invoice
    assert _pick(row, "status", "total", "subtotal", "vat_amount", "vat_rate") == ("credited", -1250, -1000, -250, 25)
    assert _pick(row, "paid_amount", "remaining_amount", "paid_at") == (0, 0, None)
    assert _amounts(mapped) == [(-2, 500, -1000, -250)]
    assert "Krediterar faktura 1038" in row["notes"]
    assert mapped.credited_invoice_ref == {"id": "1038", "invoiceNumber": "1038"}
    assert mapped.credit_note_unlinked is True

  def test_fortnox_list_form_without_a_credit_flag_is_still_a_credit_note(self) -> None:
    mapped = _import(provider_dto("fortnox_credit_list"))
    assert _pick(mapped.invoice, "status", "total", "paid_amount") == ("credited", -1250, 0)
    assert mapped.credited_invoice_ref is None
    assert MISSING_REFERENCE in mapped.invoice["notes"]

  def test_fortnox_credited_original_stays_an_ordinary_invoice(self) -> None:
    mapped = _import(provider_dto("fortnox_credited_original"))
    assert _pick(mapped.invoice, "total", "status") == (1250, "paid")
    assert mapped.credit_note_unlinked is False

  def test_briox_negative_total_document_lands_as_a_credited_kreditfaktura(self) -> None:
    mapped = _import(provider_dto("briox_credit"))
    assert _pick(mapped.invoice, "status", "total", "paid_amount") == ("credited", -1250, 0)
    assert _amounts(mapped) == [(-2, 500, -1000, -250)]
    assert mapped.credit_note_unlinked is True

  def test_keeps_the_relative_sign_of_the_rows_when_it_also_charges_something(self) -> None:
    mapped = _import(provider_dto("fortnox_mixed_signs"))
    assert _pick(mapped.invoice, "subtotal", "total") == (-900, -1125)
    assert _amounts(mapped) == [(-2, 500, -1000, -250), (1, 100, 100, 25)]
    assert _rows_total(mapped, "line_total") == mapped.invoice["subtotal"]

  def test_keeps_the_vat_sign_of_a_negative_document_whose_vat_is_positive(self) -> None:
    """A credit at 6 % outweighed in VAT by fees at 25 %. The öresavrundning stays in the net."""
    mapped = _import(provider_dto("fortnox_settlement"))
    row = mapped.invoice
    assert _pick(row, "status", "total", "subtotal", "vat_amount", "vat_rate") == ("credited", -593, Decimal("-632.15"), Decimal("39.15"), None)
    assert [_pick(i, "quantity", "unit_price", "line_total", "vat_rate", "vat_amount") for i in mapped.items] == [
      (-1, Decimal("1037.9"), Decimal("-1037.9"), 6, Decimal("-62.27")),
      (1, Decimal("155.69"), Decimal("155.69"), 25, Decimal("38.92")),
      (1, 250, 250, 25, Decimal("62.5")),
    ]
    assert _rows_total(mapped, "vat_amount") == row["vat_amount"]
    # Within the öre the migration worker allows between rows and header.
    assert abs(_rows_total(mapped, "line_total") - row["subtotal"]) <= 1
    assert row["subtotal"] + row["vat_amount"] == row["total"]

  def test_reads_no_direction_into_a_zero_total(self) -> None:
    """Kept as magnitudes the header disagrees with its rows, and the worker refuses it."""
    mapped = _import(provider_dto("fortnox_zero_total"))
    assert abs(_rows_total(mapped, "vat_amount") - mapped.invoice["vat_amount"]) > 1

  def test_keeps_the_relative_sign_of_the_rows_when_stated_in_magnitudes(self) -> None:
    credited = _line(1000, 25, 250) | {"quantity": 2, "unitPrice": _money(500)}
    mapped = _sales(net=900, vat=225, lines=[credited, _line(-100, 25, -25)])
    assert mapped.invoice["subtotal"] == -900
    assert _amounts(mapped) == [(-2, 500, -1000, -250), (1, 100, 100, 25)]


def _supplier(type_code: str | None = "381", *, sign: int = -1, paid: bool = True, balance: float = 0, **over: Any) -> MappedInvoice:
  dto = _dto(type_code, sign=sign, paid=paid, balance=balance, **{"invoiceNumber": "K-5531", **over})
  return map_supplier_invoice(dto, "user-1", "company-1", "supplier-1")


class TestSupplierKreditfaktura:
  def test_stores_the_magnitudes_beside_is_credit_note_whatever_sign_the_provider_states(self) -> None:
    negative, magnitude = _supplier(sign=-1), _supplier(sign=1)
    row = negative.invoice
    assert _pick(row, "is_credit_note", "status", "vat_treatment") == (True, "credited", "standard_25")
    assert _pick(row, "subtotal", "vat_amount", "total") == (1000, 250, 1250)
    assert _pick(row, "subtotal_sek", "vat_amount_sek", "total_sek") == (1000, 250, 1250)
    assert _pick(row, "paid_amount", "remaining_amount", "paid_at") == (0, 0, None)
    assert _amounts(negative) == [(2, 500, 1000, 250)]
    assert negative.items[0]["vat_rate"] == Decimal("0.25")
    assert magnitude.invoice == row
    assert magnitude.items == negative.items

  def test_equals_the_row_kreditera_writes_for_the_same_document(self) -> None:
    original = _supplier(None, sign=1, status="booked", paid=False, balance=1250).invoice
    native = build_supplier_credit_note_row(original | {"id": "orig-1"}, user_id="user-1", company_id="company-1", arrival_number=7, date="2026-03-10")
    migrated = _supplier().invoice
    columns = """status currency exchange_rate vat_treatment reverse_charge subtotal subtotal_sek vat_amount vat_amount_sek total total_sek
      remaining_amount is_credit_note""".split()
    assert {c: migrated[c] for c in columns} == {c: native[c] for c in columns}

  def test_collects_and_owes_nothing_even_when_called_paid_on_a_date(self) -> None:
    paid = {"paid": True, "balance": _money(0), "lastPaymentDate": "2026-03-12"}
    row = _supplier(status="paid", paymentStatus=paid).invoice
    assert _pick(row, "status", "paid_amount", "remaining_amount", "paid_at") == ("credited", 0, 0, None)

  def test_never_lands_in_a_state_credit_note_not_payable_refuses(self) -> None:
    for status in ("draft", "sent", "booked", "paid", "overdue", "cancelled", "credited"):
      assert _supplier(status=status).invoice["status"] not in ("registered", "approved", "overdue", "paid", "partially_paid"), status

  def test_flips_accounting_rows_together(self) -> None:
    """The payable leg is dropped, the 2641 row stays with no VAT on the header, the float residue is rounded away."""
    rows = [
      {"id": account, "lineExtensionAmount": _money(total), "accountNumber": account}
      for account, total in (("2440", 1250), ("4010", -1000), ("2641", -250.00000000000003))
    ]
    mapped = _supplier(lines=rows, taxTotal=None, legalMonetaryTotal={"payableAmount": _money(-1250)})
    assert [_pick(i, "account_number", "line_total") for i in mapped.items] == [("4010", 1000), ("2641", 250)]
    assert mapped.rows_mismatch is False

  def test_keeps_the_relative_sign_of_the_rows_when_it_also_charges_something(self) -> None:
    mapped = _supplier(lines=[_line(-1200, 25, -300, account="4010"), _line(200, 25, 50, account="4010")])
    assert _amounts(mapped) == [(1, 1200, 1200, 300), (-1, 200, -200, -50)]
    assert _rows_total(mapped, "line_total") == mapped.invoice["subtotal"]

  def test_keeps_the_rows_of_a_credit_note_whose_vat_has_the_other_sign_than_its_total(self) -> None:
    mapped = _supplier(
      lines=[_line(-1000, 6, -60, account="4010"), _line(400, 25, 100, account="4010")],
      taxTotal={"taxAmount": _money(40)},
      legalMonetaryTotal={"lineExtensionAmount": _money(-600), "payableAmount": _money(-560)},
    )
    assert mapped.rows_mismatch is False
    assert _pick(mapped.invoice, "is_credit_note", "subtotal", "vat_amount", "total") == (True, 600, -40, 560)
    assert [_pick(i, "line_total", "vat_amount") for i in mapped.items] == [(1000, 60), (-400, -100)]

  def test_names_the_credited_invoice_in_notes_and_hands_the_reference_on(self) -> None:
    ref = {"id": "311", "invoiceNumber": "311"}
    named = _supplier(note="Retur pall 4", creditedInvoiceRef=ref)
    assert (named.credited_invoice_ref, named.credit_note_unlinked) == (ref, True)
    assert named.invoice["notes"] == "Retur pall 4\n\nKreditfaktura importerad vid systembyte. Krediterar faktura 311 i källsystemet."
    unnamed = _supplier()
    assert unnamed.credited_invoice_ref is None
    assert MISSING_REFERENCE in unnamed.invoice["notes"]

  def test_leaves_an_ordinary_supplier_invoice_untouched(self) -> None:
    mapped = _supplier(None, sign=1, status="booked", paid=False, balance=1250, creditedInvoiceRef={"id": "9", "invoiceNumber": "9"}, note="Hej")
    assert _pick(mapped.invoice, "is_credit_note", "status", "total", "remaining_amount", "notes") == (False, "registered", 1250, 1250, "Hej")
    assert _amounts(mapped) == [(2, 500, 1000, 250)]
    assert (mapped.credit_note_unlinked, mapped.credited_invoice_ref) == (False, None)

  @pytest.mark.parametrize("provider", ["fortnox", "visma", "bokio", "briox", "bjornlunden"])
  def test_a_wire_shaped_supplier_credit_note_lands_as_a_native_shaped_kreditfaktura(self, provider: str) -> None:
    row = map_supplier_invoice(provider_dto(f"credit_{provider}"), "user-1", "company-1", "supplier-1").invoice
    assert _pick(row, "is_credit_note", "status", "total", "total_sek") == (True, "credited", 1250, 1250)
    assert _pick(row, "paid_amount", "remaining_amount", "paid_at") == (0, 0, None)
    assert row["subtotal"] >= 0
    assert row["vat_amount"] >= 0


def test_supplier_payable_effect_sek_negates_a_credit_note_and_passes_an_invoice_through() -> None:
  assert supplier_payable_effect_sek(1250, True) == -1250
  assert supplier_payable_effect_sek(-1250, True) == -1250
  assert supplier_payable_effect_sek(1250, False) == 1250
  # A row from before #2838: the provider's negative total on an unflagged row.
  assert supplier_payable_effect_sek(-1250, False) == -1250
  assert str(supplier_payable_effect_sek(0, True)) == "0"
  assert supplier_payable_effect_sek(None, True) is None
  assert supplier_payable_effect_sek(None, False) is None
