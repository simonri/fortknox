"""Port of src/lib/invoices/__tests__/quote-partial-invoice.test.ts (15): a quote invoiced in parts (crm#1196). The parts
sum to the quote to the öre (the last part takes the remainder), VAT is computed per line on each part so every rate's
base is exact, and a part never bills more than what remains."""

from typing import Any

import pytest
from api.invoices.quote_partial_invoice import QuoteInvoicePart, build_quote_part_lines, quote_part_note, quote_part_totals, resolve_quote_part, split_by_weight
from api.money import round_ore_double, sum_ore

OUT_OF_RANGE = "INVOICE_QUOTE_PART_OUT_OF_RANGE"
ALREADY_INVOICED = "INVOICE_QUOTE_ALREADY_INVOICED"


def percent(value: float) -> QuoteInvoicePart:
  return QuoteInvoicePart(percent=value)


def amount(value: float) -> QuoteInvoicePart:
  return QuoteInvoicePart(amount=value)


def line(line_total: float, **overrides: Any) -> dict[str, Any]:
  return {
    "sort_order": 0,
    "line_type": "product",
    "description": "Webbprojekt, fast pris",
    "quantity": 1,
    "unit": "st",
    "unit_price": line_total,
    "discount_percent": 0,
    "line_total": line_total,
    "vat_rate": 25,
    "revenue_account": None,
    "article_id": None,
    "dimensions": {},
    **overrides,
  }


def sent(subtotal: float, status: str = "sent") -> dict[str, Any]:
  return {"status": status, "subtotal": subtotal}


def invoice_in_parts(quote: list[dict[str, Any]], subtotal: float, parts: list[QuoteInvoicePart | None]) -> list[list[dict[str, Any]]]:
  """Invoice a quote part by part, the way convert_to_invoice chains them."""
  conversions: list[dict[str, Any]] = []
  invoices = []
  for part in parts:
    resolved = resolve_quote_part({"subtotal": subtotal}, conversions, part)
    assert resolved.ok, resolved.code
    lines = build_quote_part_lines(lines=quote, amount=resolved.amount, rest=resolved.rest, conversions=conversions)
    invoices.append(lines)
    conversions.append({"status": "sent", "subtotal": quote_part_totals(lines)["subtotal"], "items": lines})
  return invoices


def billed(quote: dict[str, Any] | float, conversions: list[dict[str, Any]], part: QuoteInvoicePart | None) -> tuple[float, bool]:
  resolved = resolve_quote_part({"subtotal": quote}, conversions, part)
  assert resolved.ok
  return resolved.amount, resolved.rest


class TestResolveQuotePart:
  def test_bills_everything_not_yet_invoiced_when_no_part_is_given(self) -> None:
    assert billed(25000, [], None) == (25000, True)
    assert billed(25000, [sent(12500)], None) == (12500, True)

  def test_reads_a_percent_as_a_share_of_the_quote_not_of_what_remains(self) -> None:
    assert billed(25000, [], percent(50)) == (12500, False)
    assert billed(25000, [sent(12500)], percent(50)) == (12500, True)

  def test_treats_a_part_within_rounding_of_the_remainder_as_the_remainder(self) -> None:
    # 40 % of 100,01 is 40,004 -> 40,00, but 40,01 remains: the last part takes it.
    assert billed(100.01, [sent(30), sent(30)], percent(40)) == (40.01, True)
    # 50 % of 999,99 rounds up to 500,00 twice; the second takes the 499,99 left.
    assert billed(999.99, [sent(500)], percent(50)) == (499.99, True)

  def test_refuses_a_part_above_what_remains_with_the_progress_to_explain_it(self) -> None:
    resolved = resolve_quote_part({"subtotal": 25000}, [sent(12500)], percent(60))
    assert (resolved.ok, resolved.code, resolved.requested) == (False, OUT_OF_RANGE, 15000)
    assert (resolved.progress.invoiced, resolved.progress.remaining) == (12500, 12500)
    assert resolve_quote_part({"subtotal": 25000}, [], amount(30000)).code == OUT_OF_RANGE
    # A part that rounds to nothing is not a part.
    assert resolve_quote_part({"subtotal": 25000}, [], amount(0.001)).code == OUT_OF_RANGE

  def test_refuses_any_conversion_of_a_fully_invoiced_quote_and_frees_a_cancelled_part_again(self) -> None:
    full = [sent(12500), sent(12500, "paid")]
    assert resolve_quote_part({"subtotal": 25000}, full, None).code == ALREADY_INVOICED
    assert resolve_quote_part({"subtotal": 25000}, full, amount(1)).code == ALREADY_INVOICED
    assert billed(25000, [sent(12500), sent(12500, "cancelled")], None) == (12500, True)

  def test_counts_an_edited_down_whole_conversion_as_a_part(self) -> None:
    # Converted whole, then edited to 12 500 before it was sent.
    assert billed(25000, [sent(12500)], None) == (12500, True)


class TestBuildQuotePartLines:
  def test_bills_50_50_of_a_one_line_fixed_price_quote_as_one_unit_at_the_share_vat_per_line(self) -> None:
    first, second = invoice_in_parts([line(25000)], 25000, [percent(50), None])
    [only] = first
    expected = {
      "line_type": "product",
      "description": "Webbprojekt, fast pris",
      "quantity": 1,
      "unit": "st",
      "unit_price": 12500,
      "discount_percent": 0,
      "line_total": 12500,
      "vat_rate": 25,
      "vat_amount": 3125,
    }
    assert {k: only[k] for k in expected} == expected
    assert quote_part_totals(first) == {"subtotal": 12500, "vat_amount": 3125, "total": 15625}
    assert quote_part_totals(second) == {"subtotal": 12500, "vat_amount": 3125, "total": 15625}

  def test_sums_30_30_40_to_the_quote_to_the_ore_per_line(self) -> None:
    quote = [line(333.33, description="Design"), line(666.67, sort_order=1, description="Utveckling", revenue_account="3041")]
    invoices = invoice_in_parts(quote, 1000, [percent(30), percent(30), percent(40)])
    assert [quote_part_totals(lines)["subtotal"] for lines in invoices] == [300, 300, 400]
    for source in quote:
      parts = [part["line_total"] for lines in invoices for part in lines if part["description"] == source["description"]]
      assert float(sum_ore(parts)) == source["line_total"]

  def test_keeps_each_vat_rate_exact_over_the_parts_of_a_mixed_rate_quote(self) -> None:
    quote = [
      line(10000.01, description="Konsulttid"),
      line(1999.99, sort_order=1, description="Kurslitteratur", vat_rate=6),
      line(333.33, sort_order=2, description="Lunch", vat_rate=12),
    ]
    invoices = invoice_in_parts(quote, 12333.33, [percent(33.33), amount(4000), None])
    assert float(sum_ore([quote_part_totals(lines)["subtotal"] for lines in invoices])) == 12333.33
    for source in quote:
      parts = [part for lines in invoices for part in lines if part["vat_rate"] == source["vat_rate"]]
      assert float(sum_ore([part["line_total"] for part in parts])) == source["line_total"]
      # VAT on each part line is the rate on that line's own base.
      assert all(part["vat_amount"] == round_ore_double(part["line_total"] * part["vat_rate"] / 100) for part in parts)

  def test_splits_a_discount_line_in_proportion_and_keeps_it_off_the_books_of_other_lines(self) -> None:
    quote = [line(10000, description="Arbete"), line(-1000, sort_order=1, description="Rabatt", revenue_account="3731")]
    first, second = invoice_in_parts(quote, 9000, [percent(50), None])
    assert [(part["description"], part["line_total"]) for part in first] == [("Arbete", 5000), ("Rabatt", -500)]
    assert [(part["description"], part["line_total"], part["revenue_account"]) for part in second] == [("Arbete", 5000, None), ("Rabatt", -500, "3731")]

  def test_keeps_text_lines_in_place_and_drops_a_product_line_whose_share_is_zero(self) -> None:
    quote = [
      line(0, line_type="text", description="Etapp 1"),
      line(1000, sort_order=1, description="Arbete"),
      line(0, sort_order=2, description="Gratis uppstartsmöte"),
    ]
    [lines] = invoice_in_parts(quote, 1000, [percent(50)])
    assert [(part["sort_order"], part["line_type"], part["description"]) for part in lines] == [(0, "text", "Etapp 1"), (1, "product", "Arbete")]

  def test_carries_article_revenue_account_and_dimensions_on_each_part_line(self) -> None:
    # The article number the quote printed stays frozen on each part (crm#1084).
    frozen = {"article_id": "art-1", "article_number": "A-100", "revenue_account": "3041", "dimensions": {"6": "P1"}}
    [[part]] = invoice_in_parts([line(2000, **frozen)], 2000, [amount(500)])
    assert {k: part[k] for k in frozen} == frozen
    assert part["line_total"] == 500

  def test_splits_the_rest_in_proportion_when_an_earlier_invoice_was_edited_onto_a_rate_the_quote_lacks(self) -> None:
    edited = {"status": "sent", "subtotal": 400, "items": [line(400, vat_rate=12)]}
    assert billed(1000, [edited], None) == (600, True)
    lines = build_quote_part_lines(lines=[line(1000)], amount=600, rest=True, conversions=[edited])
    assert quote_part_totals(lines)["subtotal"] == 600


@pytest.mark.parametrize(
  ("total", "weights", "shares"),
  [(100, [1, 1, 1], [33.34, 33.33, 33.33]), (100, [1, 2, 1], [25, 50, 25]), (0.05, [3, 3, 3], [0.01, 0.02, 0.02]), (10, [0, 0], [10, 0])],
)
def test_split_by_weight_sums_exactly_and_puts_the_rounding_on_the_heaviest_weight(total: float, weights: list[float], shares: list[float]) -> None:
  assert split_by_weight(total, weights) == shares


def test_quote_part_note_names_the_quote_the_part_and_what_came_before_in_the_document_language() -> None:
  quote: dict[str, Any] = {"quote_number": "OF-012", "quote_subtotal": 25000, "amount": 12500, "currency": "SEK"}
  assert (
    quote_part_note(language="sv", invoiced_before=0, **quote) == "Delfakturering av offert OF-012: 12\u00a0500,00 av 25\u00a0000,00 SEK exkl. moms (50 %)."
  )
  assert (
    quote_part_note(language="en", invoiced_before=12500, **quote)
    == "Partial invoice of quote OF-012: 12,500.00 of 25,000.00 SEK excl. VAT (50%). Previously invoiced: 12,500.00 SEK."
  )
