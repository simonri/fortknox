"""Port of src/lib/invoices/__tests__/pdf-template-zones.test.ts: the invoice PDF's fixed zones, read from real renders.

- every page has the footer: the statutory line and "Sida X av Y";
- pages 2 and later have the running header, and the table header repeats while the table continues;
- the summary (totals and the notice) is never split and stays on the page where the rows end when it fits there (agent
  feedback seq 1080289); a short fine print and the payment area land together on the last page (crm#242), a long one
  follows the summary and may break across pages (crm#1787), or goes to the next page so the payment area stays on the
  summary's page;
- the payment area is on one page only and never overprints the flow;
- the footer states Momsreg.nr and F-skatt only when they apply, and the seller's second address line;
- a proforma has no payment area and reserves no room for one;
- the buyer's and seller's name and address are printed in full (ML 17 kap 24 § p.5-6), and the status stamp never
  strikes through the header text.

The PDF's pages come from pypdfium2 in page order (pdfkit wrote them reversed, so the TS sorted them by the page
number their footer prints; the first test still checks every page prints its own).
"""

from dataclasses import replace
from typing import Any

import pytest
from api.invoices.pdf_parts import (
  A4_HEIGHT_PT,
  CONTENT_WIDTH_PT,
  HEADER_TEXT_MAX_WIDTH_PT,
  PAGE_PADDING_BOTTOM_PT,
  PAYMENT_AREA_HEIGHT_PT,
  STATUS_STAMP_RESERVE_PT,
  InvoiceBranding,
)
from api.invoices.pdf_template import lay_out_invoice_document, lay_out_invoice_pdf
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.pdf_doc import (
  PX_TO_PT,
  by_class,
  classes,
  dom,
  element_leaves,
  lay_out,
  own_text,
  pdf_page_texts,
  pdf_props,
  placed_texts,
  render,
  squeeze,
  tree_text,
  view,
  walk,
)

FINE_PRINT = "Vid försenad betalning debiteras dröjsmålsränta enligt räntelagen."


def rows(count: int) -> list[dict[str, Any]]:
  return [
    {
      "id": f"item-{i}",
      "invoice_id": "invoice-1",
      "sort_order": i,
      "line_type": "product",
      "description": f"Konsulttimmar vecka {i + 1}",
      "quantity": 1,
      "unit": "tim",
      "unit_price": 1000,
      "line_total": 1000,
      "vat_rate": 25,
      "vat_amount": 250,
      "created_at": "2026-09-01T00:00:00Z",
    }
    for i in range(count)
  ]


def company(**overrides: Any) -> dict[str, Any]:
  return make_company_settings(
    **{
      "company_name": "Zonbolaget AB",
      "org_number": "5566778899",
      "address_line1": "Storgatan 1",
      "address_line2": "c/o Kontoret, plan 3",
      "postal_code": "111 22",
      "city": "Stockholm",
      "bankgiro": "5050-1055",
      "invoice_show_bankgiro": True,
      "invoice_late_fee_text": FINE_PRINT,
      **overrides,
    }
  )


customer = make_customer(name="Kundbolaget AB", language="sv")


def invoice(**overrides: Any) -> dict[str, Any]:
  return make_invoice(
    **{
      "status": "sent",
      "invoice_number": "1042",
      "invoice_date": "2026-10-02",
      "due_date": "2026-11-01",
      "subtotal": 1000,
      "vat_amount": 250,
      "total": 1250,
      "remaining_amount": 1250,
      "reverse_charge_text": None,
      **overrides,
    }
  )


def pages(inv: dict[str, Any], items: list[dict[str, Any]], co: dict[str, Any] | None = None, **kwargs: Any) -> list[str]:
  return pdf_page_texts(render(pdf_props(inv, customer, items, co or company(), **kwargs)))


def page_with(text: list[str], needle: str) -> int:
  """The index of the first page that prints the needle."""
  return next(i for i, page in enumerate(text) if needle in page)


class TestFooterAndPageNumbers:
  def test_prints_the_footer_with_sida_x_av_y_on_every_page_of_a_multi_page_invoice(self) -> None:
    text = pages(invoice(), rows(40))
    assert len(text) > 1
    for index, page in enumerate(text):
      assert f"Sida {index + 1} av {len(text)}" in page
      assert "Zonbolaget AB · Storgatan 1 · c/o Kontoret, plan 3 · 111 22 Stockholm · Org.nr 556677-8899" in page

  def test_says_page_x_of_y_in_english(self) -> None:
    text = pages(invoice(), rows(40), language="en")
    assert len(text) > 1
    for index, page in enumerate(text):
      assert f"Page {index + 1} of {len(text)}" in page

  def test_states_momsreg_nr_only_for_a_vat_registered_seller_with_a_number_f_skatt_only_when_held(self) -> None:
    def footer(co: dict[str, Any]) -> str:
      return tree_text(pdf_props(invoice(), customer, rows(1), co)).replace(" ", " ")

    registered = footer(company(vat_registered=True, vat_number="SE556677889901", f_skatt=True))
    assert "Momsreg.nr SE556677889901" in registered
    assert "Godkänd för F-skatt" in registered

    not_registered = footer(company(vat_registered=False, vat_number="SE556677889901", f_skatt=False))
    assert "Momsreg.nr" not in not_registered
    assert "F-skatt" not in not_registered

  def test_prints_the_second_address_line_of_the_seller_in_the_seller_block_too(self) -> None:
    assert "c/o Kontoret, plan 3" in tree_text(pdf_props(invoice(), customer, rows(1), company())).split("\n")


LONG_NAME = "Nordljus Arkitekter och Landskapsplanerare i Stockholm Aktiebolag (publ), filial Göteborg"
LONG_ADDRESS = "Sveavägen 44, 5 tr, Att: Leverantörsreskontra, Ekonomiavdelningen centralt"
HEADER = "Tack for att du valde oss. Vi uppskattar verkligen samarbetet och ser fram emot nasta uppdrag tillsammans med er under 2027."


def paid() -> dict[str, Any]:
  return invoice(status="paid", paid_at="2026-10-20T10:00:00Z", paid_amount=1250, remaining_amount=0)


class TestIdentityBand:
  def test_prints_a_long_buyer_name_and_address_in_full_never_cut_off(self) -> None:
    long_customer = make_customer(name=LONG_NAME, address_line1=LONG_ADDRESS, language="sv")
    page1 = squeeze(pdf_page_texts(render(pdf_props(invoice(), long_customer, rows(1), company())))[0])
    assert squeeze(LONG_NAME) in page1
    assert squeeze(LONG_ADDRESS) in page1

  def test_caps_none_of_the_statutory_party_lines_seller_or_buyer(self) -> None:
    long_customer = make_customer(name=LONG_NAME, address_line1=LONG_ADDRESS, language="sv")
    # With a logo, so the logo slot (a display element, not the statutory seller block) does not repeat the name.
    co = company(company_name=f"{LONG_NAME} Säljare", logo_url="https://example.test/logo.png", invoice_show_logo=True)
    p = pdf_props(invoice(), long_customer, rows(1), co)
    root = dom(p)
    placed = placed_texts(lay_out(p))
    for value in (LONG_NAME, LONG_ADDRESS, f"{LONG_NAME} Säljare", "Storgatan 1", "c/o Kontoret, plan 3", "111 22 Stockholm"):
      # react-pdf's maxLines: here a capped line is one whose laid-out text is shorter than the value.
      lines = [el for el in root.iter() if own_text(el) == value]
      assert lines, value
      laid_out = [t for t in placed if squeeze(t.text) == squeeze(value)]
      assert laid_out, value

  def test_gives_the_header_text_one_width_paid_or_not_that_ends_left_of_the_stamp(self) -> None:
    for inv in (invoice(), paid(), invoice(status="cancelled")):
      p = pdf_props(inv, customer, rows(1), company(), branding=InvoiceBranding(header_text=HEADER))
      [header] = by_class(dom(p), "header-text")
      assert element_leaves(header) == [HEADER]
      [box] = [t for t in placed_texts(lay_out(p)) if "header-text" in (t.box.element.get("class") or "").split()]
      assert box.width <= HEADER_TEXT_MAX_WIDTH_PT + 0.01
      assert HEADER_TEXT_MAX_WIDTH_PT <= CONTENT_WIDTH_PT - STATUS_STAMP_RESERVE_PT

  def test_never_lets_the_betald_stamp_strike_through_the_header_text(self) -> None:
    [page, *_] = lay_out(pdf_props(paid(), customer, rows(1), company(), branding=InvoiceBranding(header_text=HEADER)))
    placed = placed_texts([page])
    header = next(t for t in placed if "header-text" in (t.box.element.get("class") or "").split())
    stamp = next(t for t in placed if t.text.startswith("BETALD"))
    assert header.right <= stamp.left


class TestRunningHeaderAndTableHeader:
  def test_puts_the_running_header_on_pages_2_and_later_only_and_repeats_the_table_header(self) -> None:
    text = pages(invoice(), rows(40))
    assert len(text) > 1
    running_header = "Zonbolaget AB · Faktura 1042 · Kundbolaget AB"
    assert running_header not in text[0]
    assert "BESKRIVNING" in text[0]
    for page in text[1:]:
      assert running_header in page
    # The 40 rows continue onto page 2, so its table has its header again.
    assert "Konsulttimmar vecka 40" in text[1]
    assert "BESKRIVNING" in text[1]


class TestTotalsBlockAndPaymentArea:
  # Row counts around the page-1 break: the summary and the payment area's reservation are two units, each kept whole.
  @pytest.mark.parametrize("count", [16, 18, 20, 22, 24, 26])
  def test_keeps_the_summary_whole_and_the_fine_print_with_the_payment_area_on_the_last_page(self, count: int) -> None:
    text = pages(invoice(reverse_charge_text="Omvänd betalningsskyldighet"), rows(count))
    last_row_at = page_with(text, f"Konsulttimmar vecka {count}")
    totals_at = page_with(text, "Delsumma")
    # The summary follows the rows, at most one page on, and is never split.
    assert 0 <= totals_at - last_row_at <= 1
    assert "Omvänd betalningsskyldighet" in text[totals_at]
    assert "Att betala" in text[totals_at]
    # The fine print and the payment area land together on the last page.
    assert FINE_PRINT in text[-1]
    assert "BETALNING" in text[-1]
    for page in text[:-1]:
      assert "BETALNING" not in page
      assert FINE_PRINT not in page

  def test_keeps_the_summary_on_page_1_when_only_the_payment_area_does_not_fit_there(self) -> None:
    # Agent feedback seq 1080289: 8 rows and a 9-line note printed Delsumma, moms and Att betala alone on page 2,
    # because they moved with the payment area's reservation, while page 1 was half empty.
    note = "\n".join(f"Avräkningsrad {i + 1}: mätarställning och period enligt avtal." for i in range(9))
    text = pages(invoice(notes=note, reverse_charge_text="Omvänd betalningsskyldighet"), rows(8))
    assert len(text) == 2
    page1, page2 = text
    for needle in ("Konsulttimmar vecka 8", "Avräkningsrad 9", "Delsumma", "Moms 25%", "Omvänd betalningsskyldighet", "Att betala"):
      assert needle in page1, needle
    assert FINE_PRINT not in page1
    assert "BETALNING" not in page1
    # Page 2 carries the fine print and the payment area, nothing of the summary.
    assert FINE_PRINT in page2
    assert "BETALNING" in page2
    assert "Delsumma" not in page2

  def test_renders_a_one_page_invoice_with_the_summary_the_fine_print_and_the_payment_area_on_page_1(self) -> None:
    for count in (1, 2, 6, 12):
      text = pages(invoice(reverse_charge_text="Omvänd betalningsskyldighet"), rows(count))
      assert len(text) == 1, f"{count} rows"
      for needle in ("Delsumma", "Omvänd betalningsskyldighet", "Att betala", FINE_PRINT, "BETALNING"):
        assert needle in text[0], f"{count} rows: {needle}"

  def test_places_the_fine_print_directly_under_the_summary_on_a_one_page_invoice(self) -> None:
    # The two units follow each other as the one block did: the fine print starts its own top margin under the notice
    # slot's bottom edge.
    [page] = lay_out(pdf_props(invoice(reverse_charge_text="Omvänd betalningsskyldighet"), customer, rows(2), company()))
    [notice] = [t for t in placed_texts([page]) if squeeze(t.text) == squeeze("Omvänd betalningsskyldighet")]
    [text] = [t for t in placed_texts([page]) if squeeze(t.text) == squeeze(FINE_PRINT)]
    [slot] = [b for b in walk(page) if "notice-slot" in classes(b) and type(b).__name__ == "BlockBox"]
    [fine_print] = [b for b in walk(page) if "fine-print" in classes(b) and type(b).__name__ == "BlockBox"]
    slot_bottom_edge = (slot.padding_bottom + slot.border_bottom_width) * PX_TO_PT
    assert slot_bottom_edge > 0 and fine_print.margin_top > 0
    assert text.top - notice.bottom == pytest.approx(slot_bottom_edge + fine_print.margin_top * PX_TO_PT, abs=0.05)

  def test_keeps_the_fine_print_with_the_totals_on_a_proforma_which_has_no_payment_area(self) -> None:
    for count in (16, 18, 20, 22, 24, 26):
      text = pages(invoice(document_type="proforma"), rows(count))
      assert FINE_PRINT in text[page_with(text, "Delsumma")], f"{count} rows"

  def test_never_lets_the_payment_area_overprint_the_flow_above_it(self) -> None:
    for count in (1, 18, 22, 40):
      laid_out = lay_out(pdf_props(invoice(), customer, rows(count), company()))
      placed = placed_texts([laid_out[-1]])
      fine_print = next((t for t in placed if squeeze(t.text) == squeeze(FINE_PRINT)), None)
      kicker = next((t for t in placed if t.text.lower() == "betalning"), None)
      assert fine_print is not None, f"{count} rows"
      assert kicker is not None, f"{count} rows"
      assert fine_print.bottom <= kicker.top, f"{count} rows"

  def test_keeps_the_summary_whole_and_the_fine_print_with_the_payment_area_when_a_long_rot_breakdown_has_to_split(self) -> None:
    rot_rows = [
      {
        **row,
        "description": f"Renovering av badrum etapp {i + 1}: rivning av kakel, fuktspärr, ny golvbrunn, montering av väggskivor och kakelsättning enligt ritning",  # noqa: E501
        "deduction_type": "rot",
        "deduction_amount": 300,
        "work_type": "BYGG",
        "housing_designation": "Exempelby 1:23",
      }
      for i, row in enumerate(rows(16))
    ]
    text = pages({**invoice(), "deduction_total": 4800, "deduction_personnummer_masked": None}, rot_rows)
    assert len(text) > 1
    # The summary after the breakdown is never split.
    assert "Att betala" in text[page_with(text, "Delsumma")]
    assert FINE_PRINT in text[-1]
    assert "BETALNING" in text[-1]
    for page in text[:-1]:
      assert "BETALNING" not in page
      assert FINE_PRINT not in page
    # The whole breakdown is printed.
    assert "etapp 16" in "\n".join(text)

  def test_gives_a_proforma_no_payment_area_and_no_room_for_one(self) -> None:
    p = pdf_props(invoice(document_type="proforma"), customer, rows(1), company())
    rendered = view(p)
    assert rendered["payment_area"] is None
    assert rendered["has_payment_area"] is False
    root = dom(p)
    assert by_class(root, "payment-area") == []
    assert by_class(root, "payment-spacer") == []
    assert "Bankgiro" not in tree_text(p)

  def test_closes_a_kreditfaktura_with_att_kreditera_and_the_invoice_it_credits_no_payment_rows_and_no_fine_print(self) -> None:
    credit_rows = [{**r, "unit_price": -1000, "line_total": -1000, "vat_amount": -250} for r in rows(1)]
    text = tree_text(
      pdf_props(
        invoice(credited_invoice_id="orig-1", subtotal=-1000, vat_amount=-250, total=-1250),
        customer,
        credit_rows,
        company(),
        original_invoice_number="1041",
      )
    )
    for present in ("Kredit", "Att kreditera", "Avser faktura", "Denna kreditfaktura avser och krediterar faktura nr 1041"):
      assert present in text
    for absent in ("Bankgiro", "OCR/Referens", FINE_PRINT):
      assert absent not in text

  def test_stamps_a_cancelled_invoice_makulerad_and_says_it_must_not_be_paid(self) -> None:
    text = tree_text(pdf_props(invoice(status="cancelled"), customer, rows(1), company()))
    assert "MAKULERAD" in text
    assert "Makulerad, ska inte betalas." in text
    assert "Bankgiro" not in text
    assert "UTKAST" not in text


# What the statutory information of an electricity invoice comes to: about ten lines.
LONG_TERMS = [f"Upplysning {i + 1} av 10: en uppgift som enligt gällande föreskrifter ska framgå av fakturan." for i in range(10)]
# What only the payment area prints.
PAYMENT_AREA_TEXT = ("BETALNING", "Bankgiro", "5050-1055", "OCR/Referens")
PAYMENT_AREA_LABELS = ["BETALNING", "Bankgiro", "OCR/Referens"]
FLOW_BOTTOM_PT = A4_HEIGHT_PT - PAGE_PADDING_BOTTOM_PT
PAYMENT_AREA_TOP_PT = FLOW_BOTTOM_PT - PAYMENT_AREA_HEIGHT_PT


def long_terms() -> dict[str, Any]:
  return company(invoice_credit_terms_text="\n".join(LONG_TERMS))


class TestALongFinePrint:
  """crm#1787: a long fine print was kept whole with the payment area's reservation, so once the two no longer fitted
  under the summary both moved to the next page and left page 1 mostly empty. Now the payment area stays on the page the
  summary ends on, and the fine print goes to the next page (lay_out_invoice_document, the one render path)."""

  def test_stays_on_page_1_with_the_summary_and_the_payment_area_when_all_of_it_fits_there(self) -> None:
    text = pages(invoice(), rows(1), long_terms())
    assert len(text) == 1
    for needle in ("Delsumma", "Att betala", FINE_PRINT, *LONG_TERMS, *PAYMENT_AREA_TEXT):
      assert needle in text[0], needle

  def test_keeps_the_payment_area_on_page_1_and_moves_the_fine_print_to_page_2_when_they_do_not_both_fit_there(self) -> None:
    for count in (12, 15):
      text = pages(invoice(), rows(count), long_terms())
      assert len(text) == 2, f"{count} rows"
      page1, page2 = text
      for needle in (f"Konsulttimmar vecka {count}", "Delsumma", "Att betala", *PAYMENT_AREA_TEXT):
        assert needle in page1, f"{count} rows: {needle}"
      # The fine print, the late fee text and the long terms alike, is all on page 2, and nothing of the payment area is.
      for needle in (FINE_PRINT, *LONG_TERMS):
        assert needle not in page1, f"{count} rows: {needle}"
        assert needle in page2, f"{count} rows: {needle}"
      for needle in PAYMENT_AREA_TEXT:
        assert needle not in page2, f"{count} rows: {needle}"

  def test_draws_the_payment_area_on_one_page_only_whole_never_under_the_fine_print_and_prints_every_line_once(self) -> None:
    for count in (1, 12, 16, 20, 24):
      p = pdf_props(invoice(), customer, rows(count), long_terms())
      _, payment_area_page = lay_out_invoice_document(p)
      laid_out = lay_out(replace(p, payment_area_page=payment_area_page))
      [with_area] = [page for page in laid_out if any(t.text == "BETALNING" for t in placed_texts([page]))]
      placed = placed_texts([with_area])
      area = [t for t in placed if t.text in PAYMENT_AREA_LABELS]
      assert sorted(t.text for t in area) == PAYMENT_AREA_LABELS, f"{count} rows"
      for t in area:
        assert t.top >= PAYMENT_AREA_TOP_PT - 0.01, f"{count} rows: {t.text}"
        assert t.bottom <= FLOW_BOTTOM_PT + 0.01, f"{count} rows: {t.text}"
      for t in placed:
        if t.text.startswith("Upplysning") or squeeze(t.text) == squeeze(FINE_PRINT) or t.text == "Delsumma":
          assert t.bottom <= PAYMENT_AREA_TOP_PT, f"{count} rows: {t.text}"
      printed = pages(invoice(), rows(count), long_terms())
      for line in (FINE_PRINT, *LONG_TERMS):
        assert len([page for page in printed if line in page]) == 1, f"{count} rows: {line}"

  def test_leaves_the_payment_area_after_the_fine_print_only_when_the_summary_ends_too_low_to_hold_it(self) -> None:
    left_after = 0
    for count in (1, 12, 16, 20, 24):
      text = pages(invoice(), rows(count), long_terms())
      summary_page, area_page = page_with(text, "Delsumma") + 1, page_with(text, "BETALNING") + 1
      if area_page == summary_page:
        continue
      left_after += 1
      # Asked to draw it on the summary's page, its reservation does not fit under the summary there: it lands later.
      _, placement = lay_out_invoice_pdf(pdf_props(invoice(), customer, rows(count), long_terms(), payment_area_page=summary_page))
      assert placement.summary_page == summary_page, f"{count} rows"
      assert placement.payment_area_page is not None and placement.payment_area_page > summary_page, f"{count} rows"
    assert left_after > 0

  def test_follows_the_summary_on_a_proforma_too_so_the_summary_stays_with_its_rows(self) -> None:
    text = pages(invoice(document_type="proforma"), rows(20), long_terms())
    totals_at = page_with(text, "Delsumma")
    assert totals_at == page_with(text, "Konsulttimmar vecka 20")
    assert "Att betala" in text[totals_at]
    for line in LONG_TERMS:
      assert line in "\n".join(text)
    assert "BETALNING" not in "\n".join(text)

  def test_leaves_a_fine_print_of_two_short_sentences_with_the_payment_area_as_before(self) -> None:
    terms = "Betalningsvillkor 30 dagar netto. Anmärkningar på fakturan ska göras inom 8 dagar."
    text = pages(invoice(), rows(16), company(invoice_credit_terms_text=terms))
    assert len(text) == 2
    page1, page2 = text
    assert "Delsumma" in page1
    for needle in (FINE_PRINT, terms, "BETALNING"):
      assert needle not in page1, needle
      assert needle in page2, needle
