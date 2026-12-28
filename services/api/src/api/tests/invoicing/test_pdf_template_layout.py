"""Port of src/lib/invoices/__tests__/pdf-template-layout.test.ts: the invoice PDF's page layout.

- The draft watermark must not move the document: a faint diagonal word over the page, out of the flow, on every page.
- Table rows, totals, the payment box and the notice boxes never split across a page; a section heading never ends up
  alone at a page bottom.
- Free text (line descriptions, notes) is kept together whenever it fits on a page; a note longer than a page splits
  between paragraphs (crm#260).
- Words wrap whole: no hyphenation splits a Swedish word ("Septem-ber").
- Units follow the document language ("st" prints as "pcs" in English).
- A description with line breaks keeps them.

Counterparts (tests/invoicing/pdf_doc.py): react-pdf's element props become the decisions in invoice_pdf_view and the
computed style of the laid-out boxes (`wrap={false}` is `break-inside: avoid`, `fixed` a repeated position: fixed box
or a repeated table header); @react-pdf/layout's laid-out tree is WeasyPrint's; the content-stream checks read the PDF
with pypdfium2. Where the engines differ by design (DECISIONS.md
invoicing.api.01) the case checks what the TS case protects.
"""

import ctypes
import re
from typing import Any

import pypdfium2
import pypdfium2.raw as pdfium_c
import pytest
from api.invoices.pdf_parts import (
  A4_HEIGHT_PT,
  BUILT_IN_FONT_ESTIMATE_ERROR,
  BUILT_IN_FONT_LINE_PITCH,
  COURIER_ESTIMATE_ERROR,
  CUSTOM_INVOICE_FONT_RENDER_PREFIX,
  DESCRIPTION_COLUMN_PT,
  DRAFT_WATERMARK_COLOR,
  DRAFT_WATERMARK_FONT_SIZE_PT,
  DRAFT_WATERMARK_OPACITY,
  DRAFT_WATERMARK_ROTATION_DEG,
  FULL_WIDTH_BOX_PT,
  MAX_KEEP_TOGETHER_LINES,
  NOTICE_BOX_CHROME_PT,
  NOTICE_FONT_SIZE_PT,
  PAGE_MARGIN_PT,
  PAGE_PADDING_BOTTOM_PT,
  PAGE_PADDING_TOP_PT,
  PAYMENT_AREA_HEIGHT_PT,
  TABLE_HEADER_HEIGHT_PT,
  TABLE_ROW_CHROME_PT,
  TABLE_ROW_FONT_SIZE_PT,
  USABLE_PAGE_HEIGHT_PT,
  InvoiceBranding,
  approx_width_pt,
  estimate_lines,
  fits_on_one_page,
  keep_together_line_cap,
  split_paragraphs,
  wrap_description_words,
  wrap_full_width_words,
)
from api.tests.fixtures.accounted_rows import make_company_settings, make_customer, make_invoice
from api.tests.invoicing.pdf_doc import (
  PX_TO_PT,
  Placed,
  by_class,
  classes,
  dom,
  element_leaves,
  expect_every_line_inside_its_box,
  expect_nothing_past_the_page_edge,
  lay_out,
  page_count,
  page_height_pt,
  page_text,
  page_width_pt,
  pdf_props,
  placed_texts,
  render,
  squeeze,
  text_leaves,
  view,
  walk,
)


def make_item(**overrides: Any) -> dict[str, Any]:
  return {
    "id": f"item-{overrides.get('sort_order', 0)}",
    "invoice_id": "invoice-1",
    "sort_order": 0,
    "line_type": "product",
    "description": "Konsulttimmar",
    "quantity": 10,
    "unit": "tim",
    "unit_price": 1000,
    "line_total": 10000,
    "vat_rate": 25,
    "discount_percent": 0,
    "accrual_start_date": None,
    "accrual_end_date": None,
    "product_id": None,
    "created_at": "2026-09-01T00:00:00Z",
    **overrides,
  }


company = make_company_settings(company_name="Testbrand AB", invoice_show_logo=False)
customer = make_customer(name="Kund AB")


def draft_invoice(**overrides: Any) -> dict[str, Any]:
  return make_invoice(
    **{
      "status": "draft",
      "invoice_number": None,
      "invoice_date": "2026-09-07",
      "due_date": "2026-10-07",
      "subtotal": 10000,
      "vat_amount": 2500,
      "total": 12500,
      **overrides,
    }
  )


def sent_invoice(**overrides: Any) -> dict[str, Any]:
  return make_invoice(
    **{
      "status": "sent",
      "invoice_number": "1042",
      "invoice_date": "2026-09-07",
      "due_date": "2026-10-07",
      "subtotal": 10000,
      "vat_amount": 2500,
      "total": 12500,
      **overrides,
    }
  )


def props(invoice: dict[str, Any], items: list[dict[str, Any]], **kwargs: Any) -> Any:
  return pdf_props(invoice, customer, items, company, **kwargs)


def pages_text(pages: list[Any]) -> str:
  return "".join(page_text(p) for p in pages)


def breaks_inside_avoid(box: Any) -> bool:
  return box.style["break_inside"] == "avoid"


def boxes_with_class(pages: list[Any], name: str) -> list[Any]:
  """The element's own boxes: its line and text boxes carry its element too."""
  return [b for page in pages for b in walk(page) if name in classes(b) and type(b).__name__ not in ("LineBox", "TextBox", "InlineBox")]


PAGE_TOP_PADDING = 40

# ── The PDF's paint order (the TS inflated the content streams) ───────────────────────────────────────────────────


def _object_text(obj: Any, textpage: Any) -> str:
  if obj.type == pdfium_c.FPDF_PAGEOBJ_TEXT:
    n = pdfium_c.FPDFTextObj_GetText(obj.raw, textpage.raw, None, 0)
    buf = ctypes.create_string_buffer(n * 2)
    pdfium_c.FPDFTextObj_GetText(obj.raw, textpage.raw, ctypes.cast(buf, ctypes.POINTER(pdfium_c.FPDF_WCHAR)), n)
    return buf.raw.decode("utf-16-le", "ignore").rstrip("\x00")
  if obj.type == pdfium_c.FPDF_PAGEOBJ_FORM:
    count = pdfium_c.FPDFFormObj_CountObjects(obj.raw)
    parts = []
    for i in range(count):
      child = pypdfium2.PdfObject(pdfium_c.FPDFFormObj_GetObject(obj.raw, i), page=obj.page, pdf=obj.pdf, level=obj.level + 1)
      parts.append(_object_text(child, textpage))
    return "".join(parts)
  return ""


def _is_fill(obj: Any) -> bool:
  if obj.type != pdfium_c.FPDF_PAGEOBJ_PATH:
    return False
  fill = ctypes.c_int()
  stroke = ctypes.c_int()
  pdfium_c.FPDFPath_GetDrawMode(obj.raw, ctypes.byref(fill), ctypes.byref(stroke))
  return fill.value != 0


def paint_order(pdf: bytes) -> list[list[tuple[str, str, tuple[float, float, float, float]]]]:
  """Per page, every top-level painted object in paint order: ('fill' | 'text' | 'other', its text, its bounds)."""
  doc = pypdfium2.PdfDocument(pdf)
  try:
    out = []
    for i in range(len(doc)):
      page = doc[i]
      textpage = page.get_textpage()
      seq = []
      for obj in page.get_objects(max_depth=1):
        kind = "fill" if _is_fill(obj) else "text" if obj.type in (pdfium_c.FPDF_PAGEOBJ_TEXT, pdfium_c.FPDF_PAGEOBJ_FORM) else "other"
        seq.append((kind, _object_text(obj, textpage), tuple(obj.get_bounds())))
      out.append(seq)
    return out
  finally:
    doc.close()


def _overlaps(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
  return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


# ── draft watermark ──────────────────────────────────────────────────────────────────────────────────────────────


def watermark_boxes(page: Any) -> tuple[Any, Any, Any]:
  [overlay] = [b for b in walk(page) if "draft-watermark" in classes(b)]
  [wrapper] = [b for b in walk(overlay) if "word" in classes(b)]
  [word] = [b for b in walk(wrapper) if "text" in classes(b) and type(b).__name__ == "BlockBox"]
  return overlay, wrapper, word


class TestDraftWatermark:
  """#2437: one diagonal, faint word across the page instead of a banner in the top margin. Out of the flow, on every
  page, and nothing else: the legal sentence about löpnummer is gone on purpose."""

  def test_is_a_fixed_full_page_overlay_carrying_only_the_word_utkast(self) -> None:
    p = props(draft_invoice(), [make_item()])
    [overlay_el] = by_class(dom(p), "draft-watermark")
    assert element_leaves(overlay_el) == ["UTKAST"]
    [page] = lay_out(p)
    overlay, wrapper, word = watermark_boxes(page)
    assert overlay.style["position"] == "fixed"
    assert (overlay.position_x, overlay.position_y) == (0, 0)
    assert round(overlay.margin_width() * PX_TO_PT, 3) == round(page_width_pt(page), 3)
    assert round(overlay.margin_height() * PX_TO_PT, 3) == round(page_height_pt(page), 3)
    # Rotation and opacity sit on a wrapper around the word; the word carries the type.
    assert wrapper.style["opacity"] == DRAFT_WATERMARK_OPACITY
    # Faint enough to stay background, dark enough to survive a greyscale print: the composited grey on white must
    # land between 70% and 85%.
    r, g, b = (int(DRAFT_WATERMARK_COLOR[i : i + 2], 16) for i in (1, 3, 5))
    composited = 255 - DRAFT_WATERMARK_OPACITY * (255 - (0.2126 * r + 0.7152 * g + 0.0722 * b))
    assert 0.7 < composited / 255 < 0.85
    [(name, angle)] = wrapper.style["transform"]
    assert name == "rotate"
    assert round(angle * 180 / 3.141592653589793, 6) == DRAFT_WATERMARK_ROTATION_DEG
    assert round(word.style["font_size"] * PX_TO_PT, 6) == DRAFT_WATERMARK_FONT_SIZE_PT

  def test_says_draft_on_an_english_document(self) -> None:
    p = props(draft_invoice(), [make_item()], language="en")
    [overlay] = by_class(dom(p), "draft-watermark")
    assert element_leaves(overlay) == ["DRAFT"]
    assert not any("not a valid invoice" in leaf for leaf in text_leaves(p))

  def test_is_not_rendered_for_a_numbered_sent_invoice(self) -> None:
    assert not any("UTKAST" in leaf for leaf in text_leaves(props(sent_invoice(), [make_item()])))

  def test_renders_a_real_pdf_with_the_watermark_on_each_page_of_a_long_draft(self) -> None:
    items = [make_item(sort_order=i, id=f"item-{i}", description=f"Rad {i + 1}") for i in range(60)]
    p = props(draft_invoice(), items)
    assert page_count(render(p)) > 1
    pages = lay_out(p)
    assert len(pages) > 1
    for page in pages:
      assert "UTKAST" in page_text(page)

  def test_is_painted_last_on_every_page_so_no_opaque_box_can_cover_the_word(self) -> None:
    """An overlay painted before the payment box (an opaque surface, full content width) would disappear under it on
    exactly the page that carries totals, bankgiro and OCR (skeptic finding on #2437)."""
    items = [make_item(sort_order=i, id=f"item-{i}", description=f"Rad {i + 1}") for i in range(22)]
    p = props(draft_invoice(), items)
    # The overlay is the last element of the document.
    body = dom(p).find("body")
    assert body is not None and "draft-watermark" in (list(body)[-1].get("class") or "")

    pdf = render(p)
    order = paint_order(pdf)
    assert len(order) > 1
    pages_with_word = [seq for seq in order if any(kind == "text" and "UTKAST" in text for kind, text, _ in seq)]
    assert len(pages_with_word) == len(order)
    # The page with the payment area has fills (its surface), and they come first.
    assert any(any(kind == "fill" for kind, _, _ in seq) for seq in pages_with_word)
    for seq in pages_with_word:
      at = next(i for i, (kind, text, _) in enumerate(seq) if kind == "text" and "UTKAST" in text)
      word_bounds = seq[at][2]
      # Every fill painted after the word (the page furniture of the margins) lies clear of it.
      for kind, _, bounds in seq[at + 1 :]:
        if kind == "fill":
          assert not _overlaps(bounds, word_bounds)

  def test_does_not_move_the_document_the_first_row_sits_where_it_sits_on_a_sent_invoice(self) -> None:
    items = [make_item(description="Rad 1")]

    def row_bottom(invoice: dict[str, Any]) -> float | None:
      return next((t.bottom for t in placed_texts(lay_out(props(invoice, items))) if t.page == 0 and t.text == "Rad 1"), None)

    assert row_bottom(draft_invoice()) is not None
    assert row_bottom(draft_invoice()) == row_bottom(sent_invoice())

  @pytest.mark.parametrize(
    ("language", "status", "document_type"),
    [
      ("sv", "draft", "invoice"),
      ("en", "draft", "invoice"),
      ("sv", "sent", "invoice"),
      ("en", "sent", "invoice"),
      ("sv", "draft", "quote"),
      ("en", "draft", "quote"),
    ],
  )
  def test_covers_the_page_and_keeps_the_word_on_one_line_inside_it(self, language: str, status: str, document_type: str) -> None:
    # 'sent' without a number is the corrupt-state case; it is marked too.
    invoice = {**draft_invoice(), "status": status, "document_type": document_type}
    [page, *_] = lay_out(props(invoice, [make_item()], language=language))
    overlay, wrapper, word = watermark_boxes(page)
    lines = [line for line in word.children if type(line).__name__ == "LineBox"]
    assert len(lines) == 1
    assert re.fullmatch(r"UTKAST|DRAFT", "".join(page_text(line) for line in lines))
    assert (overlay.position_x, overlay.position_y) == (0, 0)
    assert abs(overlay.margin_width() * PX_TO_PT - page_width_pt(page)) < 0.5
    assert abs(overlay.margin_height() * PX_TO_PT - page_height_pt(page)) < 0.5
    # Rotation happens at paint time around the word's centre; the unrotated ink must fit the page width so no glyph
    # is clipped once turned.
    ink = sum(run.width for run in walk(lines[0]) if type(run).__name__ == "TextBox") * PX_TO_PT
    assert ink < page_width_pt(page)
    # Centred on the page, well below the top margin.
    wrapper_top = wrapper.position_y * PX_TO_PT
    assert wrapper_top > PAGE_TOP_PADDING
    assert abs(wrapper_top + wrapper.margin_height() * PX_TO_PT / 2 - page_height_pt(page) / 2) < 0.5


# ── oversize free text ───────────────────────────────────────────────────────────────────────────────────────────


class TestOversizeFreeText:
  def test_estimates_whether_a_block_fits_on_one_page(self) -> None:
    column = DESCRIPTION_COLUMN_PT
    cap = MAX_KEEP_TOGETHER_LINES
    assert fits_on_one_page("Konsultation", column, cap) is True
    assert fits_on_one_page(None, column, cap) is True
    assert fits_on_one_page("\n".join(["Rad"] * cap), column, cap) is True
    assert fits_on_one_page("\n".join(["Rad"] * (cap + 1)), column, cap) is False
    # About 25 short words per column line; 13 lines' worth on one source line.
    assert fits_on_one_page(" ".join(["ord"] * (25 * (cap + 1))), column, cap) is False

  def test_counts_the_chunks_a_long_token_is_broken_into_not_the_source_line(self) -> None:
    # 35 W per line is one source line but three rendered chunk lines.
    wide = "\n".join(["W" * 35] * 5)
    assert estimate_lines(wide, DESCRIPTION_COLUMN_PT) == 15
    assert fits_on_one_page(wide, DESCRIPTION_COLUMN_PT, MAX_KEEP_TOGETHER_LINES) is False

  def test_keeps_the_fixed_rot_rut_cap_under_a_third_of_the_page_for_any_font(self) -> None:
    # Worst case: every line at 20pt (an uploaded font), plus row padding.
    assert MAX_KEEP_TOGETHER_LINES * 20 + 12 < 762 / 3

  def test_a_wide_glyph_description_in_the_bundled_serif_font_is_split_instead_of_clipped(self) -> None:
    description = "Leverans\n" + "\n".join(["W" * 35] * 19)
    items = [make_item(description=description, discount_percent=10), make_item(sort_order=1, id="item-1", description="Efterföljande rad", vat_rate=12)]
    pages = lay_out(props(sent_invoice(), items, branding=InvoiceBranding(font_family="Source Serif 4")))
    expect_nothing_past_the_page_edge(pages)
    assert "Efterföljande rad" in pages_text(pages)

  def test_an_80_line_description_is_split_across_pages_instead_of_clipped(self) -> None:
    description = "\n".join(f"Specifikationsrad {i + 1}" for i in range(80))
    items = [make_item(description=description), make_item(sort_order=1, id="item-1", description="Efterföljande rad")]
    pages = lay_out(props(sent_invoice(), items))
    expect_nothing_past_the_page_edge(pages)
    text = squeeze(pages_text(pages))
    assert squeeze("Specifikationsrad 80") in text
    assert squeeze("Efterföljande rad") in text

  def test_80_lines_of_notes_are_split_across_pages_instead_of_clipped(self) -> None:
    notes = "\n".join(f"Villkor {i + 1}: leverans sker enligt avtal." for i in range(80))
    pages = lay_out(props(sent_invoice(notes=notes), [make_item()]))
    expect_nothing_past_the_page_edge(pages)
    assert squeeze("Villkor 80") in squeeze(pages_text(pages))

  def test_a_free_text_row_is_budgeted_at_its_full_width_not_the_description_column(self) -> None:
    # A row's worth of 60-character lines: fits the full width, not a 160pt column.
    row_cap = keep_together_line_cap("Helvetica", TABLE_ROW_FONT_SIZE_PT, TABLE_ROW_CHROME_PT)
    text = "\n".join(["x" * 60] * row_cap)
    assert fits_on_one_page(text, FULL_WIDTH_BOX_PT, row_cap) is True
    assert fits_on_one_page(text, DESCRIPTION_COLUMN_PT, row_cap) is False
    p = props(sent_invoice(), [make_item(description=text, line_type="text", quantity=0, unit_price=0)])
    [row] = view(p)["rows"]
    assert row["text"] == text and row["keep"] is True
    [laid_out] = [b for page in lay_out(p) for b in walk(page) if type(b).__name__ == "TableRowBox" and "keep" in classes(b)]
    assert breaks_inside_avoid(laid_out)

  def test_the_rot_rut_box_splits_instead_of_clipping_when_its_line_breakdown_is_long(self) -> None:
    def rut_item(i: int, description: str) -> dict[str, Any]:
      return make_item(sort_order=i, id=f"rut-{i}", description=description, deduction_type="rut", deduction_amount=250, work_type="STAD")

    invoice = {**sent_invoice(), "deduction_total": 250}
    short = view(props(invoice, [rut_item(0, "Städning")]))
    assert short["deduction"]["title"] == "Underlag för skattereduktion"
    assert short["deduction"]["may_split"] is False

    long = [rut_item(i, f"Städning vecka {i + 1}\nExtra fönsterputs") for i in range(40)]
    pages = lay_out(props(invoice, long))
    expect_nothing_past_the_page_edge(pages)
    assert "Städning vecka 40" in pages_text(pages)

  def test_a_rot_box_with_every_row_set_stays_whole_and_ends_inside_the_page_wherever_it_lands(self) -> None:
    """#3385: a ROT invoice also prints the förening orgnr, the total incl. moms and the seller payout notice. At the
    line cap the box is still kept together; pushed towards the page bottom by the rows above it, it moves to the next
    page rather than running past the edge."""

    def rot_item(i: int) -> dict[str, Any]:
      return make_item(
        sort_order=100 + i,
        id=f"rot-{i}",
        description=f"Elarbete {i + 1}",
        deduction_type="rot",
        deduction_amount=250,
        work_type="EL",
        apartment_number="1201",
        brf_org_number="799900-0040",
      )

    rot_items = [rot_item(i) for i in range(MAX_KEEP_TOGETHER_LINES)]
    invoice = {**sent_invoice(), "deduction_total": 3000, "deduction_personnummer_masked": "19900101-XXXX"}
    box = view(props(invoice, rot_items))["deduction"]
    assert box["title"] == "Underlag för skattereduktion"
    assert box["may_split"] is False

    landed_on: set[int] = set()
    # The fixed layout keeps the totals and the box together, so the filler rows move them as one.
    for fillers in (0, 4, 8, 12, 16, 24, 32, 40):
      filler = [make_item(sort_order=i, id=f"fill-{i}", description=f"Rad {i + 1}") for i in range(fillers)]
      pages = lay_out(props(invoice, [*filler, *rot_items]))
      expect_nothing_past_the_page_edge(pages)
      texts = [page_text(p) for p in pages]
      everything = "".join(texts)
      assert "Totalt inkl. moms" in everything
      assert "799900-0040" in everything
      # The box is whole: its heading and its last row (the payout notice) are on the same page.
      heading_page = next(i for i, t in enumerate(texts) if "UNDERLAG FÖR SKATTEREDUKTION" in t)
      notice_page = next(i for i, t in enumerate(texts) if "Säljaren begär utbetalningen från Skatteverket" in t)
      assert notice_page == heading_page
      landed_on.add(heading_page)
    # The filler rows push the box across a page break at least once.
    assert len(landed_on) > 1

  def test_a_3000_character_description_without_line_breaks_is_not_clipped(self) -> None:
    description = " ".join(f"ord{i + 1}" for i in range(400))
    pages = lay_out(props(sent_invoice(), [make_item(description=description)]))
    expect_nothing_past_the_page_edge(pages)
    assert "ord400" in pages_text(pages)


# ── long tokens ──────────────────────────────────────────────────────────────────────────────────────────────────


class TestLongTokens:
  @pytest.mark.parametrize(
    "token",
    [
      "https://app.testbrand.example/invoices/pay/7c1f0b7e-3d2a-4f1c-9a8e-2b6d5c4e3f21",
      "AB-2026-09-KUND-1042-LEVERANS-SPECIFIKATION",
      "fornamn.efternamn@ekonomi.exempelforetaget.se",
      "Konsulttjänsteavtalsförlängningsdokumentationssammanställning",
    ],
  )
  def test_stay_inside_the_description_column_and_on_the_page(self, token: str) -> None:
    pages = lay_out(props(sent_invoice(), [make_item(description=f"Leverans {token}")]))
    expect_every_line_inside_its_box(pages, "Leverans")
    # The whole token is printed, not dropped by the line breaker.
    assert token in squeeze(pages_text(pages))

  def test_stay_inside_a_text_row_and_in_the_notes(self) -> None:
    url = "https://www.skatteverket.se/foretag/moms/saljavarorochtjanster/omvandbetalningsskyldighet.4.html"
    items = [make_item(description=f"Villkor: {url}", line_type="text", quantity=0, unit_price=0)]
    pages = lay_out(props(sent_invoice(notes=f"Läs mer: {url}"), items))
    expect_every_line_inside_its_box(pages, "Villkor:")
    expect_every_line_inside_its_box(pages, "Läs mer:")
    assert squeeze(pages_text(pages)).count(url) == 2


# ── page breaks ──────────────────────────────────────────────────────────────────────────────────────────────────


class TestPageBreaks:
  def test_never_splits_a_table_row_the_totals_block_or_a_notice(self) -> None:
    p = props(sent_invoice(reverse_charge_text="Omvänd betalningsskyldighet"), [make_item()])
    pages = lay_out(p)
    rows = [b for page in pages for b in walk(page) if type(b).__name__ == "TableRowBox" and "Konsulttimmar" in page_text(b)]
    assert rows and all(breaks_inside_avoid(row) for row in rows)
    [summary] = [b for page in pages for b in walk(page) if b.element is not None and b.element.get("id") == "summary" and "BlockBox" in type(b).__name__]
    assert "Delsumma" in page_text(summary) and breaks_inside_avoid(summary)
    [notice] = boxes_with_class(pages, "notice-slot")
    assert breaks_inside_avoid(notice)

  def test_draws_the_payment_area_at_a_fixed_height_above_the_footer(self) -> None:
    # react-pdf drew the area out of the flow from a fixed `render` frame; here it is positioned against the bottom of
    # the page area, over its reservation. What the TS pins holds: one fixed height, right above the footer's padding.
    for count in (1, 18):
      pages = lay_out(props(sent_invoice(), [make_item(sort_order=i, id=f"item-{i}", description=f"Rad {i + 1}") for i in range(count)]))
      [area] = boxes_with_class(pages, "payment-area")
      assert abs(area.border_height() * PX_TO_PT - PAYMENT_AREA_HEIGHT_PT) < 0.01
      bottom = (area.position_y + area.margin_height()) * PX_TO_PT
      assert bottom <= A4_HEIGHT_PT - PAGE_PADDING_BOTTOM_PT + 0.5

  def test_starts_the_payment_rows_at_x_186_and_keeps_a_40_character_payment_link_on_one_line(self) -> None:
    # Port only: react-pdf's widths include the padding, so the area's columns do too (styles.ts areaLeft, areaRowLabel).
    pages = lay_out(props(sent_invoice(payment_link_url="https://pay.example.com/invoice/abcdef0123456789abcdef"), [make_item()]))
    [middle] = boxes_with_class(pages, "area-middle")
    assert abs(middle.position_x * PX_TO_PT - (PAGE_MARGIN_PT + 14 + 132)) < 0.01
    assert abs(middle.position_x * PX_TO_PT - 186) < 0.01
    [link] = [placed for placed in placed_texts(pages) if "pay.example.com" in placed.text]
    assert link.text == "pay.example.com/invoice/abcdef0123456..." and len(link.text) == 40
    assert len(link.lines) == 1
    assert abs(link.left - (186 + 72)) < 0.01

  def test_keeps_the_table_header_with_the_rows_below_it_and_repeats_it_with_the_table(self) -> None:
    pages = lay_out(props(sent_invoice(), [make_item(sort_order=i, id=f"item-{i}", description=f"Rad {i + 1}") for i in range(40)]))
    headers = [(i, b) for i, page in enumerate(pages) for b in walk(page) if type(b).__name__ == "TableRowGroupBox" and b.is_header]
    # Repeated on every page the table continues to, in flow (not positioned), and never alone at a page bottom.
    table_pages = {i for i, page in enumerate(pages) for b in walk(page) if type(b).__name__ == "TableRowBox" and "Rad " in page_text(b)}
    assert {i for i, _ in headers} == table_pages
    assert len(table_pages) > 1
    for _, header in headers:
      assert header.style["position"] == "static"
      assert "BESKRIVNING" in page_text(header)


# ── notes placement ──────────────────────────────────────────────────────────────────────────────────────────────

NOTE = "Leverans sker vecka 42 enligt offert."
REVERSE_CHARGE = "Omvänd betalningsskyldighet"


class TestNotesPlacement:
  p = props(sent_invoice(notes=NOTE, reverse_charge_text=REVERSE_CHARGE), [make_item()])

  def first_index_of(self, needle: str) -> int:
    return next(i for i, leaf in enumerate(text_leaves(self.p)) if needle in leaf)

  def test_renders_the_note_after_the_line_items_and_before_the_totals(self) -> None:
    note_at = self.first_index_of(NOTE)
    assert note_at > self.first_index_of("Konsulttimmar")
    assert note_at < self.first_index_of("Delsumma")

  def test_leaves_the_statutory_vat_notice_where_it_was_after_the_totals(self) -> None:
    assert self.first_index_of(REVERSE_CHARGE) > self.first_index_of("Delsumma")

  def test_keeps_a_short_note_in_one_unsplittable_box(self) -> None:
    assert view(self.p)["note"]["keep"] is True
    [box] = boxes_with_class(lay_out(self.p), "note-box")
    assert breaks_inside_avoid(box)


# crm#260: payment instructions, a warning about legal action and the late-payment terms in the notes, some 20-odd
# lines. It is far shorter than a page, but the old fixed cap of 12 estimated lines let it split mid-paragraph.
PAYMENT_TERMS_NOTE = "\n".join(
  [
    "Betalningsanvisning:",
    "Beloppet ska vara oss tillhanda senast på förfallodagen. Märk betalningen med fakturanumret så att vi kan koppla den rätt.",
    "",
    "Varning om rättsliga åtgärder:",
    "Om full betalning inte har kommit in senast på förfallodagen kommer vi att ansöka om betalningsföreläggande hos Kronofogdemyndigheten utan ytterligare påminnelse.",  # noqa: E501
    "Det medför ytterligare lagstadgade kostnader för dig, bland annat ansökningsavgift och ombudsersättning, och kan leda till en betalningsanmärkning.",
    "Om du har sakliga invändningar mot kravet ska du meddela oss skriftligen så snart som möjligt och senast inom betalningsfristen.",
    "",
    "Dröjsmålsränta och förseningsersättning:",
    "Vid försenad betalning debiteras dröjsmålsränta enligt räntelagen (referensränta plus åtta procentenheter). Mot näringsidkare debiteras därtill lagstadgad förseningsersättning enligt lagen (1981:739) om ersättning för inkassokostnader m.m.",  # noqa: E501
    "",
    "Reklamation:",
    "Eventuella anmärkningar på fakturan ska göras skriftligen inom åtta dagar från fakturadatum. Efter den tiden anses fakturan godkänd.",
    "",
    "Kontakt:",
    "Frågor om fakturan besvaras av vår ekonomiavdelning på vardagar. Ange alltid fakturanumret när du hör av dig, så hjälper vi dig snabbare.",
  ]
)

BUILT_IN_FONTS = ("Helvetica", "Times-Roman", "Courier", "Source Sans 3", "Source Serif 4")


def estimate_error_for(font: str) -> float:
  """The estimate error the cap allows for in a built-in font."""
  return COURIER_ESTIMATE_ERROR if font == "Courier" else BUILT_IN_FONT_ESTIMATE_ERROR


# Text of narrow letters: where the Helvetica-based estimate errs most.
NARROW_LETTERS = "\n".join(" ".join(["llllll"] * 7) for _ in range(39))


def note_nodes(pages: list[Any], notes: str) -> list[Placed]:
  """The laid-out blocks that print the note: one per paragraph, two for a paragraph that split."""
  paragraphs = {squeeze(p) for p in split_paragraphs(notes)}
  return [
    t
    for t in placed_texts(pages)
    if "note-text" in classes(t.box)
    and squeeze(t.text) in paragraphs | {""}
    or ("note-text" in classes(t.box) and any(squeeze(t.text) and squeeze(t.text) in p for p in paragraphs))
  ]


def line_count(nodes: list[Placed]) -> int:
  return sum(len(n.lines) for n in nodes)


def expect_no_clipped_lines(nodes: list[Placed], label: str) -> None:
  """A block kept together although it is taller than the page would be cut at the page edge while its lines run on:
  the lines must fit their box."""
  for node in nodes:
    lines_height = sum(line.height for line in node.lines)
    assert lines_height <= (node.bottom - node.top) + 0.5, f"{label}: lines run past their box"


def description_nodes(pages: list[Any], text: str) -> list[Placed]:
  return [t for t in placed_texts(pages) if t.box.element is not None and t.box.element.tag == "td" and squeeze(text).startswith(squeeze(t.text)) and t.text]


class TestKeepingFreeTextTogether:
  def test_derives_the_line_cap_from_the_usable_page_height_the_line_pitch_and_the_estimate_error(self) -> None:
    # A fresh page: A4 less the running header and footer reservations and a repeated table header.
    assert abs(USABLE_PAGE_HEIGHT_PT - (A4_HEIGHT_PT - PAGE_PADDING_TOP_PT - PAGE_PADDING_BOTTOM_PT - TABLE_HEADER_HEIGHT_PT)) < 0.005
    for font in BUILT_IN_FONTS:

      def worst_case_height(lines: int, font_size_pt: float, chrome_pt: float, font: str = font) -> float:
        return lines * font_size_pt * BUILT_IN_FONT_LINE_PITCH * estimate_error_for(font) + chrome_pt

      for font_size_pt, chrome_pt in ((NOTICE_FONT_SIZE_PT, NOTICE_BOX_CHROME_PT), (TABLE_ROW_FONT_SIZE_PT, TABLE_ROW_CHROME_PT)):
        cap = keep_together_line_cap(font, font_size_pt, chrome_pt)
        # The largest count whose worst case still fits on an empty page.
        assert worst_case_height(cap, font_size_pt, chrome_pt) <= USABLE_PAGE_HEIGHT_PT
        assert worst_case_height(cap + 1, font_size_pt, chrome_pt) > USABLE_PAGE_HEIGHT_PT
    # The values the template comment quotes.
    assert keep_together_line_cap("Helvetica", NOTICE_FONT_SIZE_PT, NOTICE_BOX_CHROME_PT) == 37
    assert keep_together_line_cap("Helvetica", TABLE_ROW_FONT_SIZE_PT, TABLE_ROW_CHROME_PT) == 39
    assert keep_together_line_cap("Courier", NOTICE_FONT_SIZE_PT, NOTICE_BOX_CHROME_PT) == 20
    assert keep_together_line_cap("Courier", TABLE_ROW_FONT_SIZE_PT, TABLE_ROW_CHROME_PT) == 21

  def test_keeps_the_earlier_cap_of_about_12_lines_for_an_uploaded_font_whose_metrics_are_unknown(self) -> None:
    uploaded = f"{CUSTOM_INVOICE_FONT_RENDER_PREFIX}0123456789ab"
    assert keep_together_line_cap(uploaded, TABLE_ROW_FONT_SIZE_PT, TABLE_ROW_CHROME_PT) == MAX_KEEP_TOGETHER_LINES
    assert keep_together_line_cap(uploaded, NOTICE_FONT_SIZE_PT, NOTICE_BOX_CHROME_PT) == 11
    # The template applies it: the payment-terms note may split in an uploaded font.
    rendered = view(props(sent_invoice(notes=PAYMENT_TERMS_NOTE), [make_item()], branding=InvoiceBranding(font_family=uploaded)))
    assert rendered["note"]["keep"] is False

  def test_takes_the_chrome_and_font_sizes_from_the_stylesheet_the_template_uses(self) -> None:
    pages = lay_out(props(sent_invoice(notes="Tack för förtroendet"), [make_item()]))
    page = pages[0]
    assert round(page.margin_top * PX_TO_PT, 6) == PAGE_PADDING_TOP_PT
    assert round(page.margin_bottom * PX_TO_PT, 6) == PAGE_PADDING_BOTTOM_PT
    assert round(page.margin_left * PX_TO_PT, 6) == round(page.margin_right * PX_TO_PT, 6) == PAGE_MARGIN_PT
    [body] = [b for b in walk(page) if b.element_tag == "body"]
    assert round(body.style["font_size"] * PX_TO_PT, 6) == TABLE_ROW_FONT_SIZE_PT

    [box] = boxes_with_class(pages, "note-box")
    assert breaks_inside_avoid(box)
    chrome = box.margin_top + box.padding_top + box.padding_bottom + box.border_top_width + box.border_bottom_width
    assert round(chrome * PX_TO_PT, 6) == NOTICE_BOX_CHROME_PT
    [note_text] = boxes_with_class(pages, "note-text")
    assert round(note_text.style["font_size"] * PX_TO_PT, 6) == NOTICE_FONT_SIZE_PT

    [cell, *_] = [b for b in walk(page) if type(b).__name__ == "TableCellBox" and "Konsulttimmar" in page_text(b)]
    # The stylesheet's rule width: a collapsed border is drawn half in each neighbouring cell.
    row_chrome = cell.padding_top + cell.padding_bottom + cell.style["border_bottom_width"]
    assert round(row_chrome * PX_TO_PT, 6) == TABLE_ROW_CHROME_PT
    # Rows inherit the page's font size.
    assert round(cell.style["font_size"] * PX_TO_PT, 6) == TABLE_ROW_FONT_SIZE_PT

  def test_sets_every_built_in_font_within_the_assumed_line_pitch(self) -> None:
    notes = "Rad ett\nRad två\nRad tre\nRad fyra"
    for font in BUILT_IN_FONTS:
      pages = lay_out(props(sent_invoice(notes=notes), [make_item()], branding=InvoiceBranding(font_family=font)))
      [note] = note_nodes(pages, notes)
      assert len(note.lines) == 4, font
      pitch = sum(line.height for line in note.lines) / 4 / NOTICE_FONT_SIZE_PT
      assert pitch <= BUILT_IN_FONT_LINE_PITCH, font

  def test_renders_no_more_lines_than_the_estimate_times_the_assumed_error_in_any_built_in_font(self) -> None:
    # Prose in the narrowest description column (discount and a second VAT rate shown) is where fixed-width Courier
    # strays furthest.
    prose = re.sub(r"\n+", " ", PAYMENT_TERMS_NOTE)
    items = [make_item(description=prose, discount_percent=10), make_item(sort_order=1, id="item-1", description="Annan rad", vat_rate=12)]
    for font in BUILT_IN_FONTS:
      pages = lay_out(props(sent_invoice(notes=PAYMENT_TERMS_NOTE), items, branding=InvoiceBranding(font_family=font)))
      description_lines = line_count(description_nodes(pages, prose))
      assert description_lines > 0, font
      assert description_lines <= estimate_lines(prose, DESCRIPTION_COLUMN_PT) * BUILT_IN_FONT_ESTIMATE_ERROR, font
      note_lines = line_count(note_nodes(pages, PAYMENT_TERMS_NOTE))
      assert note_lines > 0, font
      assert note_lines <= estimate_lines(PAYMENT_TERMS_NOTE, FULL_WIDTH_BOX_PT) * BUILT_IN_FONT_ESTIMATE_ERROR, font

  def test_stays_within_the_assumed_error_on_text_of_narrow_letters_and_never_clips_it(self) -> None:
    items = [make_item(description=NARROW_LETTERS, discount_percent=10), make_item(sort_order=1, id="item-1", description="Annan rad", vat_rate=12)]
    # The same letters in the notes, told apart from the description.
    notes = NARROW_LETTERS.replace("l", "i")
    for font in BUILT_IN_FONTS:
      pages = lay_out(props(sent_invoice(notes=notes), items, branding=InvoiceBranding(font_family=font)))
      expect_nothing_past_the_page_edge(pages)
      description = description_nodes(pages, NARROW_LETTERS)
      expect_no_clipped_lines(description, font)
      expect_no_clipped_lines(note_nodes(pages, notes), font)
      description_lines = line_count(description)
      assert description_lines > 0, font
      assert description_lines <= estimate_lines(NARROW_LETTERS, DESCRIPTION_COLUMN_PT) * estimate_error_for(font), font
      note_lines = line_count(note_nodes(pages, notes))
      assert note_lines > 0, font
      assert note_lines <= estimate_lines(notes, FULL_WIDTH_BOX_PT) * estimate_error_for(font), font

  def test_moves_a_20_odd_line_payment_terms_note_to_the_next_page_whole_instead_of_splitting_it(self) -> None:
    note_cap = keep_together_line_cap("Helvetica", NOTICE_FONT_SIZE_PT, NOTICE_BOX_CHROME_PT)
    # Past the old fixed cap (which let it split), well within the derived one.
    assert estimate_lines(PAYMENT_TERMS_NOTE, FULL_WIDTH_BOX_PT) > MAX_KEEP_TOGETHER_LINES
    assert estimate_lines(PAYMENT_TERMS_NOTE, FULL_WIDTH_BOX_PT) <= note_cap

    # Enough rows that the note starts low on the first page.
    items = [make_item(sort_order=i, id=f"item-{i}", description=f"Rad {i + 1}") for i in range(20)]
    p = props(sent_invoice(notes=PAYMENT_TERMS_NOTE), items)
    assert view(p)["note"]["keep"] is True

    pages = lay_out(p)
    nodes = note_nodes(pages, PAYMENT_TERMS_NOTE)
    # Every paragraph printed once, none split in two.
    assert len(nodes) == len(split_paragraphs(PAYMENT_TERMS_NOTE))
    assert 20 <= line_count(nodes) <= 30

    # All of it on the second page, which it needed: it is taller than what was left below the last row on the first.
    assert {n.page for n in nodes} == {1}
    last_row = next(t for t in placed_texts(pages) if t.text == "Rad 20")
    assert last_row.page == 0
    note_height = sum(n.bottom - n.top for n in nodes)
    space_left = page_height_pt(pages[0]) - PAGE_PADDING_BOTTOM_PT - last_row.bottom
    assert note_height > space_left
    expect_nothing_past_the_page_edge(pages)
    expect_no_clipped_lines(nodes, "note")

  def test_keeps_a_25_line_description_row_together(self) -> None:
    description = "\n".join(f"Moment {i + 1}" for i in range(25))
    [row] = view(props(sent_invoice(), [make_item(description=description)]))["rows"]
    assert row["keep"] is True

  def test_splits_a_note_longer_than_a_page_only_between_paragraphs(self) -> None:
    def paragraph(n: int) -> str:
      return "\n".join([f"Villkor {n}:", *(f"Punkt {n}.{i + 1}: leverans och betalning sker enligt avtalet." for i in range(9))])

    notes = "\n\n".join(paragraph(i + 1) for i in range(9))
    paragraphs = split_paragraphs(notes)
    assert len(paragraphs) == 9

    p = props(sent_invoice(notes=notes), [make_item()])
    note = view(p)["note"]
    assert note["keep"] is False
    assert [para["text"] for para in note["paragraphs"]] == paragraphs
    assert all(para["keep"] for para in note["paragraphs"])

    pages = lay_out(p)
    expect_nothing_past_the_page_edge(pages)
    # Each paragraph whole in one block (a split one would show up twice), the note as a whole across pages.
    nodes = note_nodes(pages, notes)
    assert len(nodes) == 9
    expect_no_clipped_lines(nodes, "note")
    assert len({n.page for n in nodes}) > 1
    assert "Punkt 9.9" in pages_text(pages)

  def test_lays_the_paragraphs_out_line_for_line_like_the_whole_note(self) -> None:
    notes = "Rubrik:\nFörsta stycket.\n\n\nAndra stycket\nmed två rader.\n  \nSista stycket."
    style = f"font-size: {NOTICE_FONT_SIZE_PT}pt; white-space: pre-wrap; margin: 0"

    def one_page(*texts: str) -> str:
      from html import escape

      blocks = "".join(f'<div style="{style}">{escape(t)}</div>' for t in texts)
      return f'<html><head><style>@page {{ size: A4; margin: {PAGE_MARGIN_PT}pt }}</style></head><body style="margin: 0">{blocks}</body></html>'

    def lines(source: str) -> list[str]:
      [page] = lay_out(source)
      return [line.text for placed in placed_texts([page]) for line in placed.lines]

    whole = lines(one_page(notes))
    pieces = lines(one_page(*split_paragraphs(notes)))
    assert len(whole) == 8
    assert pieces == whole


class TestSplitParagraphs:
  @pytest.mark.parametrize(
    ("text", "expected"),
    [
      pytest.param("Tack för förtroendet", ["Tack för förtroendet"], id="one line"),
      pytest.param("Rad 1\nRad 2", ["Rad 1\nRad 2"], id="lines without a blank line"),
      pytest.param("A\nB\n\nC", ["A\nB\n\n", "C"], id="a blank line"),
      pytest.param("A\n\n\nB", ["A\n\n\n", "B"], id="several blank lines"),
      pytest.param("A\n  \nB", ["A\n  \n", "B"], id="a whitespace-only line"),
      pytest.param("A\r\n\r\nB", ["A\r\n\r\n", "B"], id="Windows line endings"),
      pytest.param("A\n\n  B", ["A\n\n", "  B"], id="an indented paragraph"),
      pytest.param("A\n\n", ["A\n\n"], id="trailing blank lines"),
    ],
  )
  def test_split_paragraphs(self, text: str, expected: list[str]) -> None:
    assert split_paragraphs(text) == expected
    assert "".join(split_paragraphs(text)) == text


ORDINARY_LONG_WORDS = [
  "September",
  "Konsulttimmar",
  "Öresavrundning",
  "Företagsförsäkring",
  "Marknadsföringstjänster",
  "Fastighetsskötsel",
  "Löneadministration",
  "Verksamhetsutveckling",
  "Kvartalsrapportering",
  "Redovisningskonsult",
  "Momskompensationsansökan",
  "Kommunikationsavdelningen",
  "Sammanställningsdokumentet",
  "Systemadministrationstjänst",
  "Semesterlöneskuldsberäkning",
  "Mervärdesskattedeklarationen",
]


class TestWordWrapping:
  def test_never_hyphenates_an_ordinary_word_however_long(self) -> None:
    for word in ORDINARY_LONG_WORDS:
      assert wrap_description_words(word) == [word]
      assert wrap_full_width_words(word) == [word]

  def test_gives_a_token_wider_than_the_column_break_opportunities_after_separators_and_where_the_column_is_full(self) -> None:
    url = "https://app.testbrand.example/invoices/pay/7c1f0b7e-3d2a-4f1c-9a8e-2b6d5c4e3f21"
    parts = wrap_description_words(url)
    assert "".join(parts) == url
    assert len(parts) > 1
    for part in parts:
      assert approx_width_pt(part) <= DESCRIPTION_COLUMN_PT
    assert parts[0] == "https:"

    compound = "Konsulttjänsteavtalsförlängningsdokumentationssammanställning"
    chunks = wrap_description_words(compound)
    assert "".join(chunks) == compound
    assert len(chunks) > 1
    for chunk in chunks:
      assert approx_width_pt(chunk) <= DESCRIPTION_COLUMN_PT

  def test_estimates_from_real_helvetica_metrics_and_over_estimates_unknown_glyphs(self) -> None:
    # 'a' is 556 units: 5.56pt at 10pt, times the 10% margin.
    assert abs(approx_width_pt("a") - 6.116) < 0.0005
    assert approx_width_pt("æ") > approx_width_pt("a")
    # A glyph outside Helvetica counts wider than any Latin glyph.
    assert approx_width_pt("Ш") > approx_width_pt("W")

  def test_breaks_tokens_of_wide_or_unknown_glyphs_so_they_never_overflow_the_column(self) -> None:
    for token in ("æ" * 24, "Œ" * 24, "Ш" * 24):
      assert len(wrap_description_words(token)) > 1
    items = [make_item(description=f"Ref {'æ' * 24}", discount_percent=10), make_item(sort_order=1, id="item-1", description="Annan rad", vat_rate=12)]
    expect_every_line_inside_its_box(lay_out(props(sent_invoice(), items)), "Ref ")

  def test_renders_ordinary_compounds_whole_in_the_narrowest_description_column(self) -> None:
    descriptions = [
      "Timarvode augusti, uppdrag Fastighetsskötsel 2026",
      "Utveckling av ny funktion samt Företagsförsäkring 2026",
      "Konsultarvode enligt avtal för Marknadsföringstjänster",
      "Timarvode augusti, uppdrag Verksamhetsutveckling",
      "Möte om Momskompensationsansökan",
      "Möte om Kommunikationsavdelningen",
      "Möte om Sammanställningsdokumentet",
      "Avser Systemadministrationstjänst 2026",
      "Uppdrag: Mervärdesskattedeklarationen",
    ]
    for description in descriptions:
      # Discount and a second VAT rate show every column, so the description column is at its narrowest.
      items = [make_item(description=description, discount_percent=10), make_item(sort_order=1, id="item-1", description="Annan rad", vat_rate=12)]
      pages = lay_out(props(sent_invoice(), items))
      node = next((t for t in placed_texts([pages[0]]) if squeeze(t.text) == squeeze(description)), None)
      assert node is not None, description
      for line in node.lines:
        assert not line.text.rstrip().endswith("-"), description
      # Every word of the description is printed whole on one line.
      printed_words = {w for line in node.lines for w in line.text.split()}
      assert set(description.split()) <= printed_words, description
      expect_every_line_inside_its_box(pages, description[:12])

  def test_applies_to_line_descriptions_notes_and_the_footer(self) -> None:
    # react-pdf took a hyphenationCallback (wrapDescriptionWords / wrapFullWidthWords) on these texts. The port prints
    # them without hyphenation (`hyphens: manual`, CSS's default) and each part the callback returns as an unbreakable
    # span with a break opportunity (<wbr>) between the parts, so an ordinary word is never split and a long token
    # never overflows. The footer's statutory parts are each one word (no-break spaces), cut only when wider than the
    # line.
    token = "Konsulttjänsteavtalsförlängningsdokumentationssammanställning"
    p = props(sent_invoice(notes=f"Tack för förtroendet {token}"), [make_item(description=f"Konsulttimmar {token}")])
    root = dom(p)
    [description] = [el for el in root.iter() if el.tag == "td" and "desc" in (el.get("class") or "").split()]
    [note] = by_class(root, "note-text")
    for element, wrap in ((description, wrap_description_words), (note, wrap_full_width_words)):
      assert word_parts(element)[-len(wrap(token)) :] == wrap(token)
      assert len([child for child in element.iter() if child.tag == "wbr"]) == len(wrap(token)) - 1
      assert "".join(element_leaves(element)).endswith(token)
    blocks = placed_texts(lay_out(p))
    for needle in ("Konsulttimmar", "Tack för förtroendet", "Testbrand"):
      matched = [t for t in blocks if needle in t.text]
      assert matched, needle
      for t in matched:
        assert t.box.style["hyphens"] == "manual", needle
    # An ordinary word gets no break opportunity.
    assert [el for el in dom(props(sent_invoice(notes="Tack för förtroendet"), [make_item()])).iter() if el.tag == "wbr"] == []
    # A statutory part wider than the footer line gets break opportunities and stays inside its box.
    address = "Långgatan " + "Industriområdetsförvaltningsvägen " * 5 + "12 A"
    wide = pdf_props(sent_invoice(), customer, [make_item()], {**company, "address_line1": address})
    [statutory] = by_class(dom(wide), "statutory")
    parts = wrap_full_width_words(address.replace(" ", "\u00a0"))
    assert len(parts) > 1
    printed = word_parts(statutory)
    assert any(printed[i : i + len(parts)] == parts for i in range(len(printed)))
    wide_pages = lay_out(wide)
    expect_every_line_inside_its_box(wide_pages, "Industriområdetsförvaltningsvägen")
    [footer_line] = [t for t in placed_texts(wide_pages) if "statutory" in classes(t.box)]
    assert footer_line.right <= page_width_pt(wide_pages[0]) - footer_line.left + 0.5

  def test_never_breaks_a_fitting_word_at_its_hyphen_or_slash(self) -> None:
    # react-pdf broke a line only at a space or where the hyphenationCallback cut an over-budget word; a browser engine
    # also breaks after a hyphen or slash inside a word ("F-|skatt", "E-|post", "c/|o"). Every fitting word prints whole.
    words = ["E-post", "Anna-Karin", "c/o", "F-skatt", "ROT-avdrag", "Göteborg/Mölndal"]
    for offset in range(1, 7):
      text = " ".join(["Tack", "x" * offset, *words] * 4)
      pages = lay_out(props(sent_invoice(notes=text), [make_item(description=text)]))
      matched = [t for t in placed_texts(pages) if squeeze(text) == squeeze(t.text)]
      assert len(matched) == 2, offset
      for t in matched:
        assert len(t.lines) > 1, offset
        for line in t.lines:
          assert not line.text.rstrip().endswith(("-", "/")), (offset, line.text)
          assert set(line.text.split()) <= set(text.split()), (offset, line.text)

  def test_keeps_each_statutory_part_whole_when_the_footer_line_wraps(self) -> None:
    # The statutory line breaks only between its parts (" · "), never inside "Godkänd för F-skatt" or an address
    # (pdf-template.tsx), whichever part the wrap lands on.
    wrapped = 0
    for filler in range(14, 40, 2):
      wide = pdf_props(sent_invoice(), customer, [make_item()], {**company, "f_skatt": True, "address_line1": "Långgatan " + "x" * filler})
      parts = view(wide)["statutory_line"].split(" · ")
      [footer_line] = [t for t in placed_texts(lay_out(wide)) if "statutory" in classes(t.box)]
      wrapped += len(footer_line.lines) > 1
      for line in footer_line.lines:
        assert not line.text.rstrip().endswith("-"), (filler, line.text)
        for piece in line.text.strip().strip("·").split(" · "):
          assert piece.strip() in parts, (filler, line.text)
    assert wrapped >= 5


def word_parts(element: Any) -> list[str]:
  return [el.text or "" for el in element.iter() if el.tag == "span" and el.get("class") == "w"]


class TestUnits:
  def test_print_in_english_on_an_english_invoice_and_as_stored_on_a_swedish_one(self) -> None:
    items = [make_item(unit="st")]

    def unit_words(language: str) -> list[str]:
      return [w for leaf in text_leaves(props(sent_invoice(), items, language=language)) for w in leaf.split()]

    en = unit_words("en")
    sv = unit_words("sv")
    assert "pcs" in en
    assert "st" not in en
    assert "st" in sv
    assert "pcs" not in sv


class TestMultiLineDescriptions:
  def test_keep_their_line_breaks_in_the_pdf_text(self) -> None:
    leaves = text_leaves(props(sent_invoice(), [make_item(description="Konsultation\nSeptember 2026")]))
    assert "Konsultation\nSeptember 2026" in leaves
