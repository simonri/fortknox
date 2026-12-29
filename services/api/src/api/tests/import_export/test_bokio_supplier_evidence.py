"""Port of src/lib/providers/bokio/__tests__/supplier-evidence.test.ts."""

from dataclasses import replace
from typing import Any

from api.migration_providers.bokio_attachments import BokioVoucherEvidence, BokioVoucherRef
from api.migration_providers.bokio_mapper import map_bokio_to_supplier_invoice
from api.migration_providers.bokio_supplier_evidence import enrich_bokio_supplier_invoice


def _invoice(*lines: dict[str, Any], total: float = 1250, currency: str = "SEK") -> dict[str, Any]:
  return map_bokio_to_supplier_invoice(
    {
      "id": "invoice",
      "invoiceNumber": "1001",
      "invoiceDate": "2025-12-20",
      "currency": currency,
      "totalAmount": total,
      "remainingAmount": 0,
      "supplierRef": {"id": "supplier", "name": "Supplier"},
      "lineItems": list(lines),
    }
  )


def _line(unit_price: float, tax_rate: float | None) -> dict[str, Any]:
  return {"description": "Purchase", "quantity": 1, "unitPrice": unit_price, "taxRate": tax_rate}


_PURCHASE = _line(1000, None)


def _voucher(*items: tuple[str, float, float]) -> BokioVoucherEvidence:
  rows = items or (("4000", 1000, 0), ("2641", 250, 0), ("2440", 0, 1250))
  return BokioVoucherEvidence(
    id="entry",
    ref=BokioVoucherRef("V", 1, "2026-01-02"),
    items=[{"account": account, "debit": debit, "credit": credit} for account, debit, credit in rows],
    reversing_journal_entry_id=None,
    reversed_by_journal_entry_id=None,
  )


class TestBokioSupplierEvidence:
  def test_corroborates_invoice_net_and_vat_and_preserves_the_voucher_date(self) -> None:
    result = enrich_bokio_supplier_invoice(_invoice(_PURCHASE), _voucher())
    assert result["taxTotal"]["taxAmount"]["value"] == 250
    assert result["legalMonetaryTotal"]["lineExtensionAmount"]["value"] == 1000
    assert result["lines"][0]["taxPercent"] == 25
    assert result["sourceVoucher"] == {"series": "V", "number": 1, "date": "2026-01-02"}
    evidence = result["supplierEvidence"]
    assert (evidence["vatSource"], evidence["itemsComplete"], evidence["voucherKind"]) == ("voucher", True, "registration")

  def test_does_not_treat_calculated_reverse_charge_input_vat_as_invoiced_vat(self) -> None:
    voucher = _voucher(("4000", 1000, 0), ("2645", 250, 0), ("2614", 0, 250), ("2440", 0, 1000))
    result = enrich_bokio_supplier_invoice(_invoice(_PURCHASE, total=1000), voucher)
    assert "taxTotal" not in result
    assert result["supplierEvidence"]["vatReason"] == "unsupported_vat_accounts"

  def test_refuses_a_split_that_disagrees_with_the_source_net_including_restricted_deduction(self) -> None:
    result = enrich_bokio_supplier_invoice(_invoice(_PURCHASE), _voucher(("4000", 1125, 0), ("2641", 125, 0), ("2440", 0, 1250)))
    assert "taxTotal" not in result
    assert result["supplierEvidence"]["vatReason"] == "invoice_net_mismatch"

  def test_preserves_explicit_mixed_rates_when_they_reconcile(self) -> None:
    result = enrich_bokio_supplier_invoice(_invoice(_line(100, 25), _line(100, 6), total=231))
    assert result["taxTotal"]["taxAmount"]["value"] == 31
    assert [line["taxPercent"] for line in result["lines"]] == [25, 6]
    assert result["supplierEvidence"]["itemsComplete"] is True

  def test_does_not_allocate_aggregate_vat_across_multiple_unknown_rates(self) -> None:
    result = enrich_bokio_supplier_invoice(_invoice(_line(500, None), _line(500, None)), _voucher())
    assert result["taxTotal"]["taxAmount"]["value"] == 250
    assert all("taxPercent" not in line for line in result["lines"])
    assert result["supplierEvidence"]["itemsComplete"] is False

  def test_distinguishes_cash_purchases_from_payable_settlements(self) -> None:
    cash = enrich_bokio_supplier_invoice(_invoice(_PURCHASE), _voucher(("4000", 1000, 0), ("2641", 250, 0), ("1930", 0, 1250)))
    assert cash["supplierEvidence"]["voucherKind"] == "cash_purchase"
    settlement = enrich_bokio_supplier_invoice(_invoice(_PURCHASE), _voucher(("2440", 1250, 0), ("1930", 0, 1250)))
    assert settlement["supplierEvidence"]["voucherKind"] == "settlement"
    assert "taxTotal" not in settlement

  def test_refuses_batch_amounts_reversed_entries_and_foreign_currency(self) -> None:
    batch = _voucher(("4000", 2250, 0), ("2641", 250, 0), ("2440", 0, 2500))
    assert "taxTotal" not in enrich_bokio_supplier_invoice(_invoice(_PURCHASE), batch)
    reversed_entry = replace(_voucher(), reversed_by_journal_entry_id="reversal")
    assert "taxTotal" not in enrich_bokio_supplier_invoice(_invoice(_PURCHASE), reversed_entry)
    assert "taxTotal" not in enrich_bokio_supplier_invoice(_invoice(_PURCHASE, currency="EUR"), _voucher())

  def test_keeps_absent_source_lines_and_absent_vat_unknown(self) -> None:
    result = enrich_bokio_supplier_invoice(_invoice(), _voucher())
    assert "taxTotal" not in result
    assert result["supplierEvidence"]["itemsComplete"] is False
