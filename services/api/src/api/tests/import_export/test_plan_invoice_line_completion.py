"""Port of src/extensions/general/arcim-migration/lib/__tests__/plan-invoice-line-completion.test.ts: the per-invoice
planner the hourly completion worker runs. The rows are written only when the provider's total agrees with the stored one
and the rows add up to the header the same payload established; the header VAT split is overwritten only when the stored
one holds no evidence."""

from typing import Any, cast

from api.migration_providers.complete_invoice_lines import CandidateRow, LeftAlone, PlannedWrite, plan_invoice_line_completion


def amount(value: float, currency_code: str = "SEK") -> dict[str, Any]:
  return {"value": value, "currencyCode": currency_code}


def provider_invoice(**overrides: Any) -> dict[str, Any]:
  """A hydrated Fortnox-shaped invoice: 1 000 kr net, 25 % VAT, 1 250 kr total."""
  return {
    "id": "1001",
    "invoiceNumber": "1001",
    "issueDate": "2026-03-14",
    "currencyCode": "SEK",
    "status": "paid",
    "supplier": {"name": "Leverantör AB", "identifications": []},
    "customer": {"name": "Kund AB", "identifications": []},
    "lines": [
      {
        "id": "1",
        "description": "Konsulttid",
        "quantity": 10,
        "unitCode": "h",
        "unitPrice": amount(100),
        "lineExtensionAmount": amount(1000),
        "taxPercent": 25,
      }
    ],
    "taxTotal": {"taxAmount": amount(250)},
    "legalMonetaryTotal": {"lineExtensionAmount": amount(1000), "taxInclusiveAmount": amount(1250), "payableAmount": amount(1250)},
    "paymentStatus": {"paid": True, "balance": amount(0)},
    **overrides,
  }


def stored_row(**overrides: Any) -> CandidateRow:
  """A stored row as the pre-#1745 import left it: 25 % label, 0 kr VAT, no rows."""
  row = {
    "id": "inv-1",
    "user_id": "user-1",
    "customer_id": "cust-1",
    "invoice_number": "1001",
    "invoice_date": "2026-03-14",
    "total": 1250,
    "subtotal": 1250,
    "vat_amount": 0,
    "vat_rate": 25,
    "vat_treatment": "standard_25",
    "currency": "SEK",
    "exchange_rate": None,
    **overrides,
  }
  return cast(CandidateRow, row)


def planned(row: CandidateRow, dto: dict[str, Any]) -> PlannedWrite:
  result = plan_invoice_line_completion(row, dto, "co-1")
  assert isinstance(result, PlannedWrite), result
  return result


def header_of(plan: PlannedWrite) -> dict[str, Any]:
  assert plan.header is not None
  return dict(plan.header)


class TestPlanInvoiceLineCompletion:
  def test_plans_the_rows_and_fills_a_header_that_held_no_vat_evidence(self) -> None:
    plan = planned(stored_row(), provider_invoice())
    # invoice_id is the RPC's to stamp.
    assert plan.items == [
      {
        "sort_order": 1,
        "description": "Konsulttid",
        "quantity": 10,
        "unit": "h",
        "unit_price": 100,
        "line_total": 1000,
        "vat_rate": 25,
        "vat_amount": 250,
        "line_type": "product",
      }
    ]
    # Never the total or the status.
    assert header_of(plan) == {
      "subtotal": 1000,
      "subtotal_sek": 1000,
      "vat_amount": 250,
      "vat_amount_sek": 250,
      "vat_rate": 25,
      "vat_treatment": "standard_25",
    }

  def test_plans_the_rows_but_leaves_a_header_whose_split_is_consistent(self) -> None:
    plan = planned(stored_row(vat_rate=0, vat_amount=0, subtotal=1250), provider_invoice())
    assert len(plan.items) == 1
    assert plan.header is None

  def test_fills_a_header_whose_rate_is_null(self) -> None:
    header = header_of(planned(stored_row(vat_rate=None, vat_amount=0, subtotal=1250), provider_invoice()))
    assert (header["vat_rate"], header["vat_amount"], header["subtotal"]) == (25, 250, 1000)

  def test_derives_the_sek_twins_from_the_rate_the_row_already_carries(self) -> None:
    header = header_of(planned(stored_row(currency="EUR", exchange_rate=11.2, total=1250), provider_invoice(currencyCode="EUR")))
    assert (header["subtotal"], header["subtotal_sek"], header["vat_amount"], header["vat_amount_sek"]) == (1000, 11200, 250, 2800)

  def test_refuses_rows_that_do_not_add_up_to_the_header_the_same_payload_established(self) -> None:
    """Rows priced with VAT inside, summing to the gross, beside a header that was right."""
    dto = provider_invoice(
      lines=[{"id": "1", "description": "Mugg", "quantity": 1, "unitPrice": amount(1250), "lineExtensionAmount": amount(1250), "taxPercent": 25}]
    )
    assert plan_invoice_line_completion(stored_row(), dto, "co-1") == LeftAlone("rowsMismatch")

  def test_tolerates_oresavrundning_between_the_rows_and_the_header(self) -> None:
    """Fortnox rounds Total to whole kronor; the header net absorbs the öre."""
    dto = provider_invoice(
      lines=[{"id": "1", "description": "Konsult", "quantity": 1, "unitPrice": amount(9810), "lineExtensionAmount": amount(9810), "taxPercent": 25}],
      taxTotal={"taxAmount": amount(2452.5)},
      legalMonetaryTotal={"lineExtensionAmount": amount(9810.5), "taxInclusiveAmount": amount(12263), "payableAmount": amount(12263)},
    )
    assert len(planned(stored_row(total=12263), dto).items) == 1

  def test_leaves_an_invoice_untouched_when_the_provider_total_differs(self) -> None:
    assert plan_invoice_line_completion(stored_row(total=1300, subtotal=1300), provider_invoice(), "co-1") == LeftAlone("totalMismatch")

  def test_leaves_an_invoice_untouched_when_the_provider_states_no_total_in_the_invoice_currency(self) -> None:
    """Its placeholder 0 would otherwise agree with a stored 0 and land rows under it."""
    dto = provider_invoice(
      currencyCode="EUR",
      totalUnresolved=True,
      taxTotal=None,
      legalMonetaryTotal={"payableAmount": amount(0, "EUR"), "taxInclusiveAmount": amount(0, "EUR")},
    )
    row = stored_row(total=0, subtotal=0, currency="EUR", exchange_rate=11.2)
    assert plan_invoice_line_completion(row, dto, "co-1") == LeftAlone("totalMismatch")

  def test_leaves_an_invoice_untouched_when_the_detail_form_carries_no_rows(self) -> None:
    assert plan_invoice_line_completion(stored_row(), provider_invoice(lines=[]), "co-1") == LeftAlone("noLinesAtProvider")

  def test_reverses_the_rows_of_a_kreditfaktura_the_way_the_migration_does(self) -> None:
    plan = planned(stored_row(total=-1250, subtotal=-1250), provider_invoice(invoiceTypeCode="381", status="credited"))
    item = plan.items[0]
    assert (item["quantity"], item["unit_price"], item["line_total"], item["vat_amount"]) == (-10, 100, -1000, -250)
    header = header_of(plan)
    assert (header["subtotal"], header["vat_amount"]) == (-1000, -250)
