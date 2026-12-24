"""Port of src/lib/invoices/__tests__/pdf-template-incl-vat.test.ts (19 cases): prices including moms in the line table
of a document to a private person.

A full invoice states the unit price excluding moms (ML 17 kap 24 § p.9), the taxable amount per rate and the moms;
nothing forbids stating the price including moms as well. A consumer agrees a price including moms, so a private
person's document prints, after the ex-VAT columns, the unit price and the row amount including the row's own moms. The
ex-VAT columns and the totals stay exactly as they are, and a business customer's line table is laid out exactly as
before."""

import re
from typing import Any

import pytest
from api.invoices.pdf_parts import A4_WIDTH_PT, ARTICLE_NUMBER_COLUMN_PT, DESCRIPTION_COLUMN_PT, PAGE_MARGIN_PT
from api.invoices.pdf_template import incl_vat_columns_shown, unit_price_incl_vat
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.pdf_doc import Placed, lay_out, pdf_page_texts, pdf_props, placed_texts, render, squeeze, tree_text

BUSINESS_TYPES = ("swedish_business", "eu_business", "non_eu_business")


def row(**overrides: Any) -> dict[str, Any]:
  return {
    "id": f"item-{overrides.get('sort_order', 0)}",
    "invoice_id": "inv-1",
    "sort_order": 0,
    "line_type": "product",
    "description": "Soffa tre sits",
    "quantity": 1,
    "unit": "st",
    "unit_price": 3824,
    "line_total": 3824,
    "vat_rate": 25,
    "vat_amount": 956,
    "created_at": "2026-11-01T00:00:00Z",
    **overrides,
  }


SOFA = row(sort_order=0)
DELIVERY = row(sort_order=1, description="Hemleverans", quantity=2, unit_price=199, line_total=398, vat_amount=99.5)
TEXT_ROW = row(sort_order=2, line_type="text", description="Leverans vecka 48", quantity=0, unit="", unit_price=0, line_total=0, vat_rate=0, vat_amount=0)


def person(**overrides: Any) -> dict[str, Any]:
  return make_customer(
    **{
      "name": "Anna Exempelsson",
      "customer_type": "individual",
      "org_number": None,
      "vat_number": None,
      "vat_number_validated": False,
      **overrides,
    }
  )


def invoice(**overrides: Any) -> dict[str, Any]:
  return make_invoice(
    **{
      "id": "inv-1",
      "status": "sent",
      "invoice_number": "1001",
      "invoice_date": "2026-11-02",
      "due_date": "2026-12-02",
      "subtotal": 4222,
      "vat_amount": 1055.5,
      "total": 5277.5,
      "remaining_amount": 5277.5,
      **overrides,
    }
  )


def render_text(
  *,
  customer: dict[str, Any] | None = None,
  items: list[dict[str, Any]] | None = None,
  inv: dict[str, Any] | None = None,
  company: dict[str, Any] | None = None,
) -> str:
  return tree_text(pdf_props(inv or invoice(), customer or person(), items or [SOFA, DELIVERY], company or make_company_settings()))


def line_table(text: str) -> list[str]:
  """The text from the table header to the end of the rows. A quantity and its unit are one leaf here ("1 st")."""
  start = text.index("Beskrivning") if "Beskrivning" in text else text.index("Description")
  end = re.search(r"\n(Delsumma|Subtotal)\n", text)
  assert end is not None
  return text[start : end.start()].split("\n")


def amount(formatted: str) -> str:
  return formatted.replace(" ", "\u00a0")


class TestInclVatColumnsForAPrivatePerson:
  def test_prints_the_unit_price_and_the_amount_including_moms_after_the_ex_vat_figures(self) -> None:
    assert line_table(render_text()) == [
      "Beskrivning",
      "Antal",
      "à-pris",
      "Belopp",
      "à-pris",
      "inkl. moms",
      "Belopp",
      "inkl. moms",
      "Soffa tre sits",
      "1 st",
      amount("3 824,00"),
      amount("3 824,00"),
      amount("4 780,00"),
      amount("4 780,00"),
      "Hemleverans",
      "2 st",
      "199,00",
      "398,00",
      "248,75",
      "497,50",
    ]

  def test_leaves_the_totals_exactly_as_a_business_customer_gets_them(self) -> None:
    def totals(text: str) -> str:
      return text[text.index("\nDelsumma\n") :]

    for_person = totals(render_text())
    assert for_person == totals(render_text(customer=make_customer(name="Anna Exempelsson")))
    assert amount("4 222,00") in for_person
    assert amount("1 055,50") in for_person

  def test_prints_a_0_percent_row_with_the_same_amount_in_both_next_to_a_row_with_moms(self) -> None:
    book = row(sort_order=1, description="Presentkort", unit_price=500, line_total=500, vat_rate=0, vat_amount=0)
    table = line_table(render_text(items=[SOFA, book]))
    # Description, quantity and unit, à-pris, moms, belopp, then the two incl-VAT figures.
    assert table[table.index("Presentkort") :] == ["Presentkort", "1 st", "500,00", "0%", "500,00", "500,00", "500,00"]

  def test_names_the_columns_in_english_on_an_english_language_document(self) -> None:
    text = render_text(customer=person(language="en"))
    assert "Unit price\nincl. VAT" in text
    assert "Amount\nincl. VAT" in text
    assert "4,780.00" in text

  def test_keeps_a_text_row_full_width_and_prints_it_once(self) -> None:
    table = line_table(render_text(items=[SOFA, TEXT_ROW]))
    assert table.count("Leverans vecka 48") == 1
    assert table[-1] == "Leverans vecka 48"
    placed = placed_texts(lay_out(pdf_props(invoice(), person(), [SOFA, TEXT_ROW], make_company_settings())))
    [text_cell] = [p for p in placed if p.text == "Leverans vecka 48"]
    assert text_cell.right == pytest.approx(A4_WIDTH_PT - PAGE_MARGIN_PT, abs=0.01)

  def test_prints_none_when_no_row_carries_moms_a_seller_that_is_not_vat_registered(self) -> None:
    text = render_text(
      items=[row(vat_rate=0, vat_amount=0)],
      company=make_company_settings(vat_registered=False),
      inv=invoice(subtotal=3824, vat_amount=0, total=3824, remaining_amount=3824),
    )
    assert "inkl. moms" not in text


class TestWhichDocumentsGetTheColumns:
  def test_a_quote_a_proforma_and_a_credit_note_to_a_private_person_get_them(self) -> None:
    quote = render_text(inv=invoice(document_type="quote", valid_until="2026-12-31"))
    proforma = render_text(inv=invoice(document_type="proforma"))
    credit = render_text(
      inv=invoice(credited_invoice_id="inv-0", subtotal=-3824, vat_amount=-956, total=-4780),
      items=[row(unit_price=-3824, line_total=-3824, vat_amount=-956)],
    )
    for text in (quote, proforma):
      assert "à-pris\ninkl. moms" in text
      assert amount("4 780,00") in text
    assert "Belopp\ninkl. moms" in credit
    assert amount("-4 780,00") in credit

  def test_a_foljesedel_prints_no_prices_so_none(self) -> None:
    assert "inkl. moms" not in render_text(inv=invoice(document_type="delivery_note"))

  @pytest.mark.parametrize("customer_type", BUSINESS_TYPES)
  def test_a_business_customer_of_any_kind_gets_none(self, customer_type: str) -> None:
    text = render_text(customer=make_customer(customer_type=customer_type))
    assert "inkl. moms" not in text
    assert amount("4 780,00") not in text


class TestARotRutInvoiceToAPrivatePerson:
  CLEANING = row(
    description="Hemstädning",
    quantity=4,
    unit="tim",
    unit_price=380,
    line_total=1520,
    vat_amount=380,
    deduction_type="rut",
    deduction_amount=950,
    labor_hours=4,
    work_type="STAD",
  )
  AMOUNTS = {"subtotal": 1520, "vat_amount": 380, "total": 1900, "remaining_amount": 950, "deduction_total": 950}

  def test_prints_the_hourly_price_including_moms_on_the_row_and_the_total_incl_moms_once_in_the_totals(self) -> None:
    text = render_text(inv=invoice(**self.AMOUNTS), items=[self.CLEANING])
    table = line_table(text)
    assert table[table.index("Hemstädning") :] == [
      "Hemstädning",
      "4 tim",
      "380,00",
      amount("1 520,00"),
      "475,00",
      amount("1 900,00"),
    ]
    assert text.split("\n").count("Totalt inkl. moms") == 1
    assert "Underlag för skattereduktion" in text

  def test_renders_on_one_page_with_the_box_the_totals_and_the_payment_area(self) -> None:
    pages = pdf_page_texts(
      render(
        pdf_props(
          invoice(**{**self.AMOUNTS, "subtotal": 1640, "vat_amount": 410, "total": 2050, "remaining_amount": 1100}),
          person(),
          [self.CLEANING, row(sort_order=1, description="Städmaterial", unit_price=120, line_total=120, vat_amount=30)],
          make_company_settings(bankgiro="5050-1055", invoice_show_bankgiro=True),
        )
      )
    )
    assert len(pages) == 1
    for printed in ("À-PRIS", "INKL. MOMS", "475,00", "UNDERLAG FÖR SKATTEREDUKTION", "Att betala"):
      assert printed in pages[0]


class TestUnitPriceInclVatAndInclVatColumnsShown:
  @pytest.mark.parametrize(
    ("unit_price", "vat_rate", "vat_amount", "expected"),
    [
      (3824, 25, 956, 4780),
      (89.29, 12, 10.71, 100),
      (94.34, 6, 5.66, 100),
      # 571,30 kr at 25 % is exactly 142,825 kr of moms: half an öre up.
      (571.3, 25, 142.83, 714.13),
      (-3824, 25, -956, -4780),
    ],
  )
  def test_adds_the_rows_own_moms_to_the_unit_price_to_the_ore(self, unit_price: float, vat_rate: int, vat_amount: float, expected: float) -> None:
    assert unit_price_incl_vat({"unit_price": unit_price, "vat_rate": vat_rate, "vat_amount": vat_amount}) == expected

  def test_leaves_the_unit_price_as_it_is_on_a_row_without_moms(self) -> None:
    assert unit_price_incl_vat({"unit_price": 500, "vat_rate": 0, "vat_amount": 0}) == 500
    # A rate on a row that stores no moms prints like its amount: unchanged.
    assert unit_price_incl_vat({"unit_price": 500, "vat_rate": 25, "vat_amount": 0}) == 500

  def test_needs_a_private_person_a_document_with_prices_and_a_row_with_moms(self) -> None:
    individual = {"customer_type": "individual"}
    assert incl_vat_columns_shown(individual, "invoice", [SOFA]) is True
    assert incl_vat_columns_shown(individual, "quote", [SOFA]) is True
    assert incl_vat_columns_shown(individual, "proforma", [SOFA]) is True
    assert incl_vat_columns_shown(individual, "delivery_note", [SOFA]) is False
    assert incl_vat_columns_shown({"customer_type": "swedish_business"}, "invoice", [SOFA]) is False
    assert incl_vat_columns_shown(individual, "invoice", [row(vat_rate=0, vat_amount=0)]) is False
    # A text row's rate never counts.
    assert incl_vat_columns_shown(individual, "invoice", [{**TEXT_ROW, "vat_rate": 25}]) is False


# Laid out: the page as WeasyPrint places it.


def laid_out_table(customer: dict[str, Any], items: list[dict[str, Any]], show_article_number: bool) -> list[Placed]:
  """The line table's texts, the header's top as 0."""
  document = pdf_props(
    make_invoice(id="inv", status="sent", invoice_number="1001"),
    customer,
    items,
    make_company_settings(invoice_show_article_number=show_article_number),
  )
  texts = placed_texts(lay_out(document)[:1])
  header = next(t for t in texts if t.text == "BESKRIVNING")
  last = next(t for t in texts if squeeze(t.text) == squeeze(items[-1]["description"]))
  origin, end = header.top, last.top
  table = [t for t in texts if origin - 0.01 <= t.top <= end + 0.01]
  for text in table:
    text.top -= origin
  return table


def pinned(texts: list[Placed]) -> list[tuple[str, float, float, float]]:
  return [(t.text, round(t.top, 1), round(t.left, 2), round(t.right, 2)) for t in texts]


class TestABusinessCustomersLineTableLaidOut:
  """The geometry the line table had before the incl-VAT columns existed: the same texts at the same places. The left
  and right edges are react-pdf's; the tops are WeasyPrint's (the cell's own box, a slightly different row pitch)."""

  SIMPLE = [SOFA, DELIVERY]
  EVERY_COLUMN = [
    row(article_id="a", article_number="SO-300", discount_percent=10, line_total=3441.6, vat_amount=860.4),
    row(id="b", sort_order=1, description="Bok om möbler", unit_price=300, line_total=300, vat_rate=6, vat_amount=18),
  ]

  @pytest.mark.parametrize("customer_type", BUSINESS_TYPES)
  def test_is_unchanged_with_the_usual_columns(self, customer_type: str) -> None:
    assert pinned(laid_out_table(make_customer(customer_type=customer_type), self.SIMPLE, False)) == [
      ("BESKRIVNING", 0, 40, 307.28),
      ("ANTAL", 0, 307.28, 380.55),
      ("À-PRIS", 0, 380.55, 465.1),
      ("BELOPP", 0, 465.1, 555.28),
      ("Soffa tre sits", 13.3, 40, 307.28),
      ("1 st", 13.3, 307.28, 380.55),
      (amount("3 824,00"), 13.3, 380.55, 465.1),
      (amount("3 824,00"), 13.3, 465.1, 555.28),
      ("Hemleverans", 34.1, 40, 307.28),
      ("2 st", 34.1, 307.28, 380.55),
      ("199,00", 34.1, 380.55, 465.1),
      ("398,00", 34.1, 465.1, 555.28),
    ]

  def test_is_unchanged_with_every_column_article_number_a_second_rate_a_discount(self) -> None:
    table = pinned(laid_out_table(make_customer(), self.EVERY_COLUMN, True))
    assert [cell for cell in table if cell[0].strip()] == [
      ("ART.NR", 0, 40, 96.13),
      ("BESKRIVNING", 0, 96.13, 313.75),
      ("ANTAL", 0, 313.75, 373),
      ("À-PRIS", 0, 373, 441.35),
      ("MOMS", 0, 441.35, 482.37),
      ("BELOPP", 0, 482.37, 555.28),
      ("SO-300", 13.3, 40, 96.13),
      # Beside the discount line the description is a block of its own, inside the cell's padding.
      ("Soffa tre sits", 18.7, 96.13, 305.75),
      ("Rabatt 10 %", 28.8, 96.13, 305.75),
      ("1 st", 13.3, 313.75, 373),
      (amount("3 824,00"), 13.3, 373, 441.35),
      ("25%", 13.3, 441.35, 482.37),
      (amount("3 441,60"), 13.3, 482.37, 555.28),
      ("Bok om möbler", 43.6, 96.13, 313.75),
      ("1 st", 43.6, 313.75, 373),
      ("300,00", 43.6, 373, 441.35),
      ("6%", 43.6, 441.35, 482.37),
      ("300,00", 43.6, 482.37, 555.28),
    ]


class TestAPrivatePersonsLineTableLaidOutWithEveryColumn:
  # Article number, a second rate and a discount: the description column at its narrowest, and amounts as wide as a
  # consumer sale gets.
  ITEMS = [
    row(
      article_id="a",
      article_number="SO-300-EK",
      description="Soffa tre sits i ek, Mervärdesskattedeklarationen",
      quantity=2,
      unit_price=249_999,
      discount_percent=10,
      line_total=449_998.2,
      vat_amount=112_499.55,
    ),
    row(id="b", sort_order=1, description="Bok om möbler", unit_price=300, line_total=300, vat_rate=6, vat_amount=18),
  ]

  @pytest.fixture
  def table(self) -> list[Placed]:
    return laid_out_table(person(), self.ITEMS, True)

  def test_fits_the_page_no_cell_overlaps_the_next_no_figure_overflows_its_column(self, table: list[Placed]) -> None:
    rows: dict[float, list[Placed]] = {}
    for text in table:
      assert text.left >= PAGE_MARGIN_PT - 0.01, text.text
      assert text.right <= A4_WIDTH_PT - PAGE_MARGIN_PT + 0.01, text.text
      # A right-aligned cell's ink always reaches its right edge: what a figure takes is its glyph runs.
      assert text.glyphs <= text.width + 0.5, f"{text.text!r} overflows its column"
      rows.setdefault(round(text.top, 2), []).append(text)
    for cells in rows.values():
      cells.sort(key=lambda cell: cell.left)
      for before, after in zip(cells, cells[1:], strict=False):
        assert after.left >= before.right - 0.01, f"{before.text} | {after.text}"
    # The figures, including the incl-VAT ones.
    texts = [t.text for t in table]
    for figure in ("249 999,00", "312 498,75", "449 998,20", "562 497,75"):
      assert amount(figure) in texts

  def test_keeps_the_description_and_article_number_columns_as_wide_as_their_wrap_budgets(self, table: list[Placed]) -> None:
    description = next(t for t in table if t.text.startswith("Soffa tre sits"))
    article = next(t for t in table if t.text == "SO-300-EK")
    assert description.width >= DESCRIPTION_COLUMN_PT
    assert article.width >= ARTICLE_NUMBER_COLUMN_PT
    # An ordinary compound still prints whole, never hyphenated.
    assert any("Mervärdesskattedeklarationen" in line.text for line in description.lines)
    assert not any(line.text.endswith("-") for line in description.lines)

  def test_sets_each_incl_vat_heading_on_two_lines_the_figure_and_then_inkl_moms(self, table: list[Placed]) -> None:
    for heading in ("À-PRIS", "BELOPP"):
      placed = next(t for t in table if t.text == f"{heading}INKL. MOMS")
      assert [line.text for line in placed.lines] == [heading, "INKL. MOMS"]
      assert placed.glyphs <= placed.width + 0.5, heading
