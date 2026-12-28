"""Port of src/lib/invoices/__tests__/pdf-template-article-number.test.ts (7 cases): the article number column on the
invoice PDF (crm#1084). Printed only when the company turned invoice_show_article_number on and a row carries the number
frozen onto it from its article; a free-text row leaves the cell blank, a text row stays full width, and an invoice
without any article number prints as before."""

from typing import Any

from api.invoices.pdf_template import article_number_column_shown
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.pdf_doc import expect_every_line_inside_its_box, lay_out, pdf_page_texts, pdf_props, placed_texts, render, squeeze, tree_text


def row(**overrides: Any) -> dict[str, Any]:
  return {
    "id": f"item-{overrides.get('sort_order', 0)}",
    "invoice_id": "inv-1",
    "sort_order": 0,
    "line_type": "product",
    "description": "Konsulttimme",
    "quantity": 2,
    "unit": "tim",
    "unit_price": 1000,
    "line_total": 2000,
    "vat_rate": 25,
    "vat_amount": 500,
    "created_at": "2026-10-14T00:00:00Z",
    **overrides,
  }


FROM_ARTICLE = row(sort_order=0, article_id="art-1", article_number="A-100")
FREE_TEXT = row(sort_order=1, description="Resa till kund", article_id=None, article_number=None)
TEXT_ROW = row(sort_order=2, line_type="text", description="Avser oktober", quantity=0, unit="", unit_price=0, line_total=0, vat_rate=0, vat_amount=0)


def props(items: list[dict[str, Any]], show: bool | None, language: str = "sv", **invoice: Any) -> Any:
  return pdf_props(
    make_invoice(**{"id": "inv-1", "status": "sent", "invoice_number": "1001", "total": 2500, **invoice}),
    make_customer(language=language),
    items,
    make_company_settings(invoice_show_article_number=show),
  )


class TestArticleNumberColumnOnTheInvoicePdf:
  def test_prints_the_column_and_the_number_when_the_setting_is_on(self) -> None:
    text = tree_text(props([FROM_ARTICLE, FREE_TEXT, TEXT_ROW], True))
    for printed in ("Art.nr", "A-100", "Resa till kund", "Avser oktober"):
      assert printed in text

  def test_names_the_column_in_english_on_an_english_language_invoice(self) -> None:
    text = tree_text(props([FROM_ARTICLE], True, "en"))
    assert "Item no." in text
    assert "A-100" in text

  def test_prints_neither_the_column_nor_the_number_while_the_setting_is_off_the_default(self) -> None:
    for setting in (False, None):
      text = tree_text(props([FROM_ARTICLE, FREE_TEXT], setting))
      assert "Art.nr" not in text
      assert "A-100" not in text

  def test_prints_no_empty_column_when_no_row_carries_a_number(self) -> None:
    assert "Art.nr" not in tree_text(props([FREE_TEXT, TEXT_ROW], True))

  def test_lays_out_in_the_renderer_a_long_number_wraps_inside_its_cell_instead_of_failing_the_render(self) -> None:
    long_number = "LONGARTICLENUMBER-2026-0001"
    # vat_rate 12 on one row prints the VAT column too: the narrowest the article column gets.
    document = props([FROM_ARTICLE, {**FREE_TEXT, "vat_rate": 12}, row(sort_order=3, article_number=long_number)], True)
    text = "\n".join(pdf_page_texts(render(document)))
    assert "A-100" in text
    assert "Konsulttimme" in text
    expect_every_line_inside_its_box(lay_out(document), long_number)

  def test_keeps_the_columns_inside_the_page_with_the_article_number_column_shown(self) -> None:
    # Port-only: the widths are CSS percentages here (react-pdf's flex shares the row by itself).
    rates = [FROM_ARTICLE, {**FREE_TEXT, "vat_rate": 12}]
    for document in (props([FROM_ARTICLE], True), props(rates, True), props([FROM_ARTICLE], True, document_type="delivery_note")):
      plain = {squeeze(p.text).lower(): p for p in placed_texts(lay_out(document))}
      last = plain["belopp"] if "belopp" in plain else plain["antal"]
      assert abs(last.right - (595.28 - plain["art.nr"].left)) < 1


class TestArticleNumberColumnShown:
  ON = {"invoice_show_article_number": True}

  def test_needs_the_setting_and_a_row_with_amounts_that_carries_a_number(self) -> None:
    assert article_number_column_shown(self.ON, [FROM_ARTICLE]) is True
    assert article_number_column_shown({"invoice_show_article_number": False}, [FROM_ARTICLE]) is False
    assert article_number_column_shown({}, [FROM_ARTICLE]) is False
    assert article_number_column_shown(self.ON, [FREE_TEXT]) is False
    assert article_number_column_shown(self.ON, [row(article_number="   ")]) is False

  def test_ignores_a_number_on_a_row_that_prints_full_width_text_rows(self) -> None:
    assert article_number_column_shown(self.ON, [{**TEXT_ROW, "article_number": "A-100"}]) is False
