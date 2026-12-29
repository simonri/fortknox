"""Port of src/extensions/general/arcim-migration/lib/__tests__/entity-mapper-vat.test.ts and entity-mapper-visma-
currency.test.ts: the VAT of an imported invoice is observed in its payload, never assumed."""

from decimal import Decimal
from typing import Any

from api.migration_providers.entity_mapper import MappedInvoice, fx_rate_key, map_sales_invoice, map_supplier_invoice
from api.tests.import_export.provider_dtos import provider_dto


def _money(value: float, currency: str = "SEK") -> dict[str, Any]:
  return {"value": value, "currencyCode": currency}


def _totals(gross: float, vat: float | None = None, net: float | None = None, currency: str = "SEK") -> dict[str, Any]:
  stated: dict[str, Any] = {"legalMonetaryTotal": {"payableAmount": _money(gross, currency)}, "currencyCode": currency}
  if net is not None:
    stated["legalMonetaryTotal"]["lineExtensionAmount"] = _money(net, currency)
  if vat is not None:
    stated["taxTotal"] = {"taxAmount": _money(vat, currency)}
  return stated


def _line(net: float, percent: float | None = None, **over: Any) -> dict[str, Any]:
  return {"id": "1", "lineExtensionAmount": _money(net), "taxPercent": percent, **over}


def _dto(totals: dict[str, Any], lines: tuple[dict[str, Any], ...]) -> dict[str, Any]:
  return {
    "id": "4",
    "invoiceNumber": "4",
    "issueDate": "2025-11-01",
    "status": "sent",
    "lines": list(lines),
    "paymentStatus": {"paid": False, "balance": totals["legalMonetaryTotal"]["payableAmount"]},
    **totals,
  }


def _sales(totals: dict[str, Any], *lines: dict[str, Any]) -> MappedInvoice:
  return map_sales_invoice(_dto(totals, lines), "user-1", "company-1", "counterparty-1")


def _supplier(totals: dict[str, Any], *lines: dict[str, Any]) -> MappedInvoice:
  return map_supplier_invoice(_dto(totals, lines), "user-1", "company-1", "counterparty-1")


def _vat(mapped: MappedInvoice) -> tuple[Any, Any]:
  return mapped.invoice["vat_rate"], mapped.invoice["vat_treatment"]


class TestSalesVatIsObservedNeverAssumed:
  def test_does_not_claim_25_percent_when_the_payload_states_no_vat(self) -> None:
    """The reported record: Fortnox list form, 1 845 000 kr, no rows. Only the gross is known, so only it is asserted."""
    mapped = _sales(_totals(1845000))
    row = mapped.invoice
    assert mapped.vat_unresolved is True
    assert (row["vat_rate"], row["vat_amount"], row["total"], row["subtotal"]) == (None, 0, 1845000, 1845000)

  def test_splits_gross_into_net_and_vat_when_the_provider_states_the_vat_total(self) -> None:
    mapped = _sales(_totals(1845000, vat=369000))
    assert mapped.vat_unresolved is False
    assert (mapped.invoice["subtotal"], mapped.invoice["vat_amount"]) == (1476000, 369000)
    assert _vat(mapped) == (25, "standard_25")

  def test_classifies_12_and_6_percent_from_the_observed_ratio(self) -> None:
    assert _vat(_sales(_totals(1120, vat=120))) == (12, "reduced_12")
    assert _vat(_sales(_totals(1060, vat=60))) == (6, "reduced_6")

  def test_calls_a_genuine_0_percent_sek_sale_momsfritt(self) -> None:
    assert _vat(_sales(_totals(1845000, vat=0))) == (0, "exempt")

  def test_calls_a_0_percent_foreign_currency_sale_an_export(self) -> None:
    assert _vat(_sales(_totals(1845000, vat=0, currency="EUR")))[1] == "export"

  def test_prefers_a_rate_stated_on_a_line_over_one_divided_out_of_the_totals(self) -> None:
    assert _vat(_sales(_totals(1845000, vat=369000), _line(1476000, 25)))[0] == 25
    # The totals here divide out to 12 %: the line's own rate decides (the TS case's totals say 25 % both ways).
    assert _vat(_sales(_totals(1120, vat=120), _line(1000, 6)))[0] == 6

  def test_tolerates_provider_rounding_when_dividing_the_rate_out(self) -> None:
    assert _vat(_sales(_totals(1249.99, vat=249.99)))[0] == 25

  def test_leaves_the_rate_none_for_a_non_swedish_rate(self) -> None:
    assert _vat(_sales(_totals(1190, vat=190, currency="EUR")))[0] is None


class TestSalesLinesCarryTheVatTheEngineBooks:
  def test_derives_a_line_amount_from_the_rate_when_only_the_rate_is_stated(self) -> None:
    item = _sales(_totals(1250, vat=250), _line(1000, 25)).items[0]
    assert (item["line_total"], item["vat_rate"], item["vat_amount"]) == (1000, 25, 250)

  def test_stores_vat_rate_none_for_a_mixed_rate_invoice(self) -> None:
    mapped = _sales(_totals(1310, vat=310), _line(1000, 25), _line(1000, 6))
    assert mapped.invoice["vat_rate"] is None
    # The money is per line, which is what the booking engine groups on.
    assert [(i["vat_rate"], i["vat_amount"]) for i in mapped.items] == [(25, 250), (6, 60)]

  def test_does_not_label_a_line_25_percent_when_nothing_established_a_rate(self) -> None:
    item = _sales(_totals(1845000), _line(1000)).items[0]
    assert (item["vat_rate"], item["vat_amount"]) == (0, 0)


class TestSupplierVat:
  def test_flags_an_unresolved_payload(self) -> None:
    mapped = _supplier(_totals(1250))
    assert mapped.vat_unresolved is True
    assert (mapped.invoice["vat_amount"], mapped.invoice["subtotal"]) == (0, 1250)

  def test_stores_the_line_rate_as_a_fraction(self) -> None:
    item = _supplier(_totals(1250, vat=250), _line(1000, 25, accountNumber="4010")).items[0]
    assert (item["vat_rate"], item["vat_amount"]) == (Decimal("0.25"), 250)

  def test_keeps_a_foreign_rate(self) -> None:
    item = _supplier(_totals(119, vat=19, currency="EUR"), _line(100, 19, accountNumber="4010")).items[0]
    assert (item["vat_rate"], item["vat_amount"]) == (Decimal("0.19"), 19)


class TestTheReportedFortnoxInvoice:
  def test_list_form_is_imported_without_a_fabricated_rate(self) -> None:
    mapped = map_sales_invoice(provider_dto("fortnox_list"), "user-1", "company-1", "counterparty-1")
    assert (mapped.vat_unresolved, mapped.invoice["vat_rate"]) == (True, None)

  def test_detail_form_is_imported_with_the_vat_fortnox_stated(self) -> None:
    mapped = map_sales_invoice(provider_dto("fortnox_detail"), "user-1", "company-1", "counterparty-1")
    row = mapped.invoice
    assert mapped.vat_unresolved is False
    assert (row["subtotal"], row["vat_amount"], row["total"]) == (1476000, 369000, 1845000)
    assert _vat(mapped) == (25, "standard_25")
    assert (mapped.items[0]["line_total"], mapped.items[0]["vat_amount"]) == (1476000, 369000)
    assert row["subtotal"] + row["vat_amount"] == row["total"]


HOODIE = _line(5028.8, 25, description="Hoodie", quantity=14, unitPrice=_money(359.2), taxAmount=_money(1257.2))
SIZES = _line(0, 0, description="5 st M, 8 st L, 1 st XL", quantity=0, unitPrice=_money(0), taxAmount=_money(0))


class TestFreeTextRows:
  """Fortnox ships "5 st M, 8 st L" as a row with Total 0 and VAT 0."""

  def test_does_not_let_a_text_row_state_a_0_percent_rate_beside_the_priced_rows(self) -> None:
    assert _vat(_sales(_totals(6286, vat=1257.2, net=5028.8), HOODIE, SIZES)) == (25, "standard_25")

  def test_lands_a_text_row_as_text_with_no_amounts_and_a_priced_row_as_product(self) -> None:
    hoodie, sizes = _sales(_totals(6286, vat=1257.2, net=5028.8), HOODIE, SIZES).items
    assert (hoodie["line_type"], hoodie["quantity"], hoodie["line_total"], hoodie["vat_rate"]) == ("product", 14, Decimal("5028.8"), 25)
    assert (sizes["line_type"], sizes["description"]) == ("text", "5 st M, 8 st L, 1 st XL")
    assert [sizes[column] for column in ("quantity", "unit_price", "line_total", "vat_amount")] == [0, 0, 0, 0]

  def test_still_reports_a_genuinely_mixed_invoice_as_mixed(self) -> None:
    lines = [_line(1000, 25, quantity=1, taxAmount=_money(250)), _line(100, 6, quantity=1, taxAmount=_money(6))]
    assert _vat(_sales(_totals(1356, vat=256, net=1100), *lines)) == (None, "standard_25")
    # The highest stated rate decides the treatment, not the blend.
    assert _vat(_sales(_totals(2180, vat=180), _line(1000, 12), _line(1000, 6))) == (None, "reduced_12")


def test_a_foreign_visma_invoice_stores_euro_amounts_and_the_source_sek_total() -> None:
  """entity-mapper-visma-currency.test.ts."""
  rates: Any = {fx_rate_key("EUR", "2026-03-10"): {"currency": "EUR", "rate": Decimal("11.2"), "date": "2026-03-09"}}
  mapped = map_sales_invoice(provider_dto("visma_eur"), "user-1", "company-1", "customer-1", rates)
  row = mapped.invoice
  assert mapped.fx_unresolved is None
  assert (row["currency"], row["subtotal"], row["vat_amount"], row["total"]) == ("EUR", 8000, 2000, 10000)
  assert (row["exchange_rate"], row["total_sek"], row["vat_amount_sek"]) == (Decimal("11.2"), 112000, 22400)
