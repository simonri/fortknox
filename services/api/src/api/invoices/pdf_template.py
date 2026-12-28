"""src/lib/invoices/pdf-template.tsx and the stylesheet of pdf/styles.ts (ported early by invoicing.api.01): the
invoice PDF, built from the same fixed zones (identity band, running header, rows, totals block, payment area,
footer, overlays) as a Jinja2 HTML template that WeasyPrint renders (PLAN 4.6).

`invoice_pdf_view` is the component body: every decision the TSX makes (titles, stamps, the notice slot, the VAT
breakdown, the ROT/RUT and grön teknik underlag, the payment area) is made here on plain data, so the template only
lays it out. The text it prints is Accounted's, checked against react-pdf's PDFs by the text-parity fixture
(tests/parity/invoicing/invoice_pdf_text.expected.json.gz).

Layout differences that come from the engine, not the document (DECISIONS.md, invoicing.api.01): react-pdf's
`render` callbacks become CSS page margin boxes (the running header on pages 2+, the footer with "Sida x av y"). The
payment area is drawn at the bottom of the page its reservation lands on. The TSX recorded the pages of the summary and
of the reservation from `render` callbacks; here they are the pages of the two elements' anchors.
"""

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from markupsafe import Markup, escape

from api.common.invariants.org_number import format_org_number_display
from api.common.zod import js_trim
from api.invoices import pdf_parts as P
from api.invoices.deduction_personnummer import masked_deduction_personnummer
from api.invoices.delivery_address import delivery_address_lines
from api.invoices.display import is_text_like_line
from api.invoices.fine_print import invoice_fine_print
from api.invoices.line_amounts import compute_line_vat
from api.invoices.payment_qr import InvoicePdfPaymentQr
from api.invoices.pdf_payment_area import build_pdf_payment_area, document_has_payment_area, resolve_pdf_paid_state
from api.invoices.postal_address import format_postal_address, postal_place_line
from api.invoices.rot_rut_rules import GRON_TEKNIK_WORK_TYPES, work_type_label
from api.invoices.rounding import get_amount_to_pay
from api.invoices.seller_registered_office import seller_registered_office
from api.money import round_ore_double, to_double
from api.vat import service as vat

TEMPLATES_DIR = Path(__file__).parent / "templates"
TEMPLATE_NAME = "invoice_pdf.html"


@dataclass(frozen=True, slots=True)
class InvoicePdfProps:
  """InvoicePDF's props. `invoice` may carry `deduction_personnummer_masked` (the preview's plaintext, masked)."""

  invoice: Mapping[str, Any]
  customer: Mapping[str, Any]
  items: Sequence[Mapping[str, Any]]
  company: Mapping[str, Any]
  original_invoice_number: str | None = None
  is_preview: bool | None = None
  language: str | None = None
  branding: P.InvoiceBranding | None = None
  payment_qr: InvoicePdfPaymentQr | None = None
  # The @font-face source (a data URL) of a company's uploaded font, registered under branding.font_family.
  custom_font_src: str | None = None
  # Draw the payment area on this page, the one the summary ends on, and start a long fine print on the page after it
  # instead of above it. Set by lay_out_invoice_document when a first render showed the fine print pushing the payment
  # area off that page. Ignored without a long fine print.
  payment_area_page: int | None = None


@dataclass(frozen=True, slots=True)
class InvoicePdfPlacement:
  """Where a rendered invoice put its summary and its payment area, as WeasyPrint laid it out (1-based pages)."""

  # A long fine print and a payment area: a second render may move the fine print after the payment area.
  fine_print_can_follow: bool
  # The page the summary (Delsumma to Att betala) is on.
  summary_page: int | None
  # The page the payment area's reservation is on: where the payment area is drawn.
  payment_area_page: int | None


def article_number_column_shown(company: Mapping[str, Any], items: Sequence[Mapping[str, Any]]) -> bool:
  """Whether the line table prints the article number column (crm#1084): the company's setting is on and at least one row
  with amounts carries a number, so a free-text invoice prints as before."""
  if company.get("invoice_show_article_number") is not True:
    return False
  return any(not is_text_like_line(item) and _trim(item.get("article_number")) for item in items)


def incl_vat_columns_shown(customer: Mapping[str, Any], document_type: str, items: Sequence[Mapping[str, Any]]) -> bool:
  """Whether the line table prints the prices including moms after the ex-VAT columns: on a document with prices to a
  private person, when a row carries VAT. The ex-VAT unit price and amount (ML 17 kap 24 § p.9) stay as they are; these
  two columns come in addition. A document without VAT on any row (a seller that is not VAT-registered, an export) would
  print the same figures twice, so it gets none."""
  if customer.get("customer_type") != "individual":
    return False
  if document_type == "delivery_note":
    return False
  return any(not is_text_like_line(item) and to_double(item.get("vat_rate") or 0) > 0 for item in items)


def unit_price_incl_vat(item: Mapping[str, Any]) -> float:
  """A row's unit price including moms: the unit price plus its VAT at the row's own rate (compute_line_vat, the one
  per-line VAT rule), to the öre. A row that carries no VAT prints its unit price unchanged, like its amount."""
  unit_price = to_double(item.get("unit_price") or 0)
  rate = 0 if to_double(item.get("vat_amount") or 0) == 0 else (item.get("vat_rate") or 0)
  return round_ore_double(unit_price + compute_line_vat(unit_price, rate))


# The TSX's column flex shares (pdf/styles.ts col*) with the padding each column keeps on its right.
_COLUMN_FLEX = {"article_number": (1.1, 6), "description": (4.6, 8), "qty": (1.3, 0), "price": (1.5, 0), "vat": (0.9, 0), "total": (1.6, 0)}


def _column_widths(columns: Sequence[str]) -> list[float]:
  """Each column's width in points as react-pdf's flexbox shares the row: the padding first, the rest by flex."""
  flex = [_COLUMN_FLEX[name] for name in columns]
  unit = (P.CONTENT_WIDTH_PT - sum(padding for _, padding in flex)) / sum(share for share, _ in flex)
  return [share * unit + padding for share, padding in flex]


def build_pdf_vat_breakdown(items: Sequence[Mapping[str, Any]]) -> dict[float, dict[str, float]]:
  """The Map<rate, {base, vat}> in first-seen order, summed in doubles."""
  by_rate: dict[float, dict[str, float]] = {}
  for item in items:
    if is_text_like_line(item):
      continue
    rate = to_double(item.get("vat_rate") if item.get("vat_rate") is not None else 0)
    group = by_rate.setdefault(rate, {"base": 0.0, "vat": 0.0})
    group["base"] += to_double(item.get("line_total"))
    group["vat"] += to_double(item.get("vat_amount") or 0)
  return by_rate


def _document_names(invoice: Mapping[str, Any], lang: str) -> tuple[str, str]:
  labels = P.PDF_LABELS[lang]
  if invoice.get("credited_invoice_id"):
    return labels["titleCreditNote"], labels["nameCreditNote"]
  doc_type = invoice.get("document_type") or "invoice"
  if doc_type == "proforma":
    return labels["titleProforma"], labels["nameProforma"]
  if doc_type == "quote":
    return labels["titleQuote"], labels["nameQuote"]
  if doc_type == "delivery_note":
    return labels["titleDeliveryNote"], labels["nameDeliveryNote"]
  return labels["titleInvoice"], labels["nameInvoice"]


def qr_path_in_points(vector: Any) -> str:
  """The bank-app path scaled to the 96pt slot: every number times PAYMENT_QR_PT / size, to three decimals."""
  import re

  from api.common.js_json import js_number
  from api.money import js_math_round

  scale = P.PAYMENT_QR_PT / vector.size
  return re.sub(r"-?\d+(?:\.\d+)?", lambda m: js_number(js_math_round(float(m.group()) * scale * 1000) / 1000), vector.path)


def _num_text(value: Any) -> str:
  """A JS number rendered as a React text child (String(n))."""
  from api.common.js_json import js_number

  if value is None:
    return ""
  if isinstance(value, str):
    return value
  return js_number(to_double(value))


def _trim(value: Any) -> str:
  return js_trim(value) if isinstance(value, str) else ""


_BREAKABLE_SPACE = re.compile(r"([ \t\n\r\f\v]+)")


def _with_break_opportunities(wrap: Callable[[str], list[str]]) -> Callable[[Any], Markup]:
  """react-pdf's `hyphenationCallback`: a line breaks only at a space or between the parts `wrap` cuts a word into, so
  a word that fits its budget stays whole and a wider one is cut where the callback cuts it. Each part is an
  unbreakable `span.w` (a browser engine would also break after a hyphen or slash inside it, as in "F-skatt") with a
  break opportunity (<wbr>) between the parts. No-break spaces keep a word whole."""

  def apply(value: Any) -> Markup:
    text = "" if value is None else str(value)
    out: list[Markup] = []
    for piece in _BREAKABLE_SPACE.split(text):
      if not piece or _BREAKABLE_SPACE.fullmatch(piece):
        out.append(escape(piece))
      else:
        out.append(Markup("<wbr>").join(Markup('<span class="w">%s</span>') % part for part in wrap(piece)))
    return Markup("").join(out)

  return apply


break_description_words = _with_break_opportunities(P.wrap_description_words)
break_article_number_words = _with_break_opportunities(P.wrap_article_number_words)
break_full_width_words = _with_break_opportunities(P.wrap_full_width_words)


def invoice_pdf_view(props: InvoicePdfProps) -> dict[str, Any]:
  """Everything the template prints, decided as InvoicePDF decides it."""
  invoice, customer, items, company = props.invoice, props.customer, list(props.items), props.company
  lang = props.language or customer.get("language") or "sv"
  labels = P.PDF_LABELS[lang]
  branding = props.branding
  resolved = P.resolve_branding(branding)
  row_line_cap = P.keep_together_line_cap(resolved.font_family, P.TABLE_ROW_FONT_SIZE_PT, P.TABLE_ROW_CHROME_PT)
  note_line_cap = P.keep_together_line_cap(resolved.font_family, P.NOTICE_FONT_SIZE_PT, P.NOTICE_BOX_CHROME_PT)
  is_credit_note = bool(invoice.get("credited_invoice_id"))
  title, name = _document_names(invoice, lang)
  currency = invoice.get("currency")

  deduction_total = to_double(invoice.get("deduction_total") or 0)
  masked = None
  if deduction_total > 0:
    masked = invoice.get("deduction_personnummer_masked")
    if masked is None:
      masked = masked_deduction_personnummer(invoice)

  billable = [item for item in items if not is_text_like_line(item)]
  has_gron_teknik = any(item.get("deduction_type") == "gron_teknik" for item in items)

  def line_incl_vat(item: Mapping[str, Any]) -> float:
    return round_ore_double(to_double(item.get("line_total") or 0) + to_double(item.get("vat_amount") or 0))

  def sum_incl_vat(rows: Sequence[Mapping[str, Any]]) -> float:
    total = 0.0
    for row in rows:
      total += line_incl_vat(row)
    return round_ore_double(total)

  gron_eligible = sum_incl_vat([i for i in billable if i.get("deduction_type") == "gron_teknik"]) if has_gron_teknik else 0.0
  gron_by_type: list[dict[str, Any]] = []
  if has_gron_teknik:
    for work in GRON_TEKNIK_WORK_TYPES:
      matching = [i for i in billable if i.get("deduction_type") == "gron_teknik" and _trim(i.get("work_type")) == work["code"]]
      if matching:
        gron_by_type.append({"label": work["label"], "amount": sum_incl_vat(matching)})
  gron_other = sum_incl_vat([i for i in billable if not i.get("deduction_type")]) if has_gron_teknik else 0.0

  has_per_line_vat = any(item.get("vat_rate") is not None for item in billable)
  unique_rates = {to_double(item["vat_rate"]) if item.get("vat_rate") is not None else None for item in billable} if has_per_line_vat else set()
  show_vat_column = has_per_line_vat and len(unique_rates) > 1
  vat_by_rate = build_pdf_vat_breakdown(billable) if has_per_line_vat else {}
  doc_type = invoice.get("document_type") or "invoice"
  is_delivery_note = doc_type == "delivery_note"
  is_proforma = doc_type == "proforma"
  is_quote = doc_type == "quote"
  show_article_number_column = article_number_column_shown(company, items)
  show_incl_vat_columns = incl_vat_columns_shown(customer, doc_type, items)

  amount_to_pay = get_amount_to_pay(invoice, company)
  paid_state = resolve_pdf_paid_state(invoice, doc_type, is_credit_note, amount_to_pay.to_pay)
  payment_area = build_pdf_payment_area(
    invoice=invoice,
    company=company,
    lang=lang,
    doc_type=doc_type,
    is_credit_note=is_credit_note,
    amount_to_pay=amount_to_pay.to_pay,
    paid_state=paid_state,
    original_invoice_number=props.original_invoice_number,
    payment_qr=props.payment_qr,
  )
  has_payment_area = document_has_payment_area(doc_type, is_credit_note)
  status = invoice.get("status")
  is_draft_marked = status != "cancelled" and not props.is_preview and (status == "draft" or not invoice.get("invoice_number"))

  stamp: dict[str, str] | None = None
  if status == "cancelled":
    stamp = {"text": labels["stampCancelled"], "tone": "void"}
  elif props.is_preview or is_draft_marked or is_credit_note or doc_type != "invoice":
    stamp = None
  elif paid_state is not None and paid_state.kind == "paid":
    stamp = {"text": f"{labels['stampPaid']} {paid_state.paid_date}" if paid_state.paid_date else labels["stampPaid"], "tone": "paid"}
  elif status == "credited":
    stamp = {"text": labels["stampCredited"], "tone": "void"}

  header_text = _trim(branding.header_text) if branding else ""
  footer_text = _trim(branding.footer_text) if branding else ""
  show_logo = company.get("invoice_show_logo")
  logo_url = company.get("logo_url") if (show_logo is None or show_logo) else None
  number_line = f"{labels['numberPrefix']} {invoice['invoice_number']}" if invoice.get("invoice_number") else labels["titlePreview"]

  seller_country_code = company.get("country") or "SE"
  seller_country = vat.get_country_name(seller_country_code, lang) if customer.get("country") and customer.get("country") != seller_country_code else None

  vat_registered_false = company.get("vat_registered") is False
  invoice_vat_zero = invoice.get("vat_amount") is not None and to_double(invoice.get("vat_amount")) == 0
  if vat_registered_false and invoice_vat_zero:
    vat_notice: str | None = labels["notVatRegisteredNotice"]
  elif invoice.get("reverse_charge_text"):
    vat_notice = P.localize_vat_notice(invoice["reverse_charge_text"], lang)
  elif invoice.get("vat_treatment") == "exempt":
    vat_notice = labels["exemptNotice"]
  else:
    vat_notice = None
  notices = [n for n in (vat_notice, labels["proformaNotice"] if is_proforma else labels["quoteNotice"] if is_quote else None) if n]

  fine_print: list[str] = []
  if not (is_quote or is_delivery_note or is_credit_note):
    texts = invoice_fine_print(company, lang, late_interest_invoice=invoice.get("is_late_interest_invoice") is True)
    fine_print = [t for t in (texts.late_fee, texts.credit_terms) if t is not None]
  # A short fine print travels with the payment area, or with the totals when there is none, so it can never be stranded
  # alone on a page (crm#242); a long one follows the totals as ordinary text and may break across pages (crm#1787).
  fine_print_travels_whole = P.fits_on_one_page("\n".join(fine_print), P.FULL_WIDTH_BOX_PT, P.FINE_PRINT_KEEP_TOGETHER_LINES)
  # A long fine print may follow the payment area instead: the payment area then stays on the page the summary ends on,
  # and the fine print starts on the next page.
  fine_print_can_follow = has_payment_area and len(fine_print) > 0 and not fine_print_travels_whole
  if not fine_print:
    fine_print_place = None
  elif fine_print_travels_whole:
    fine_print_place = "with_payment_area" if has_payment_area else "with_summary"
  elif fine_print_can_follow and props.payment_area_page is not None:
    fine_print_place = "after_payment_area"
  else:
    fine_print_place = "after_summary"

  has_deduction_box = not is_delivery_note and not is_credit_note and deduction_total > 0
  deduction_fits = not has_deduction_box or P.fits_on_one_page(
    "\n".join(str(i.get("description")) for i in items if i.get("deduction_type")), P.FULL_WIDTH_BOX_PT, P.MAX_KEEP_TOGETHER_LINES
  )

  registered_office = seller_registered_office(company)
  statutory_parts = [
    company.get("company_name"),
    company.get("address_line1"),
    company.get("address_line2"),
    postal_place_line(company),
    f"{P.bare_label(labels['orgNoLong'])} {format_org_number_display(company['org_number'])}" if company.get("org_number") else None,
    # Säte when the company has set it (crm#1604); never the postal town.
    f"{P.bare_label(labels['registeredOffice'])} {registered_office}" if registered_office else None,
    f"{P.bare_label(labels['vatRegNo'])} {company['vat_number']}" if company.get("vat_registered") is not False and company.get("vat_number") else None,
    labels["fSkatt"] if company.get("f_skatt") else None,
  ]
  # Each part stays whole: a line that has to wrap breaks between the parts (no-break spaces, as the TSX wrote them);
  # the template prints the line through break_full_width_words, so only a part wider than the line is cut, and only
  # where wrapFullWidthWords cuts it.
  statutory_line = " · ".join(str(part).replace(" ", "\u00a0") for part in statutory_parts if part)

  deduction: dict[str, Any] | None = None
  if has_deduction_box:
    rows: list[tuple[str, str]] = []
    if masked:
      rows.append((P.bare_label(labels["deductionPersonnummer"]), masked))
    housing = next((i.get("housing_designation") for i in items if i.get("housing_designation")), None)
    apartment = next((i.get("apartment_number") for i in items if i.get("apartment_number")), None)
    brf = next((i.get("brf_org_number") for i in items if i.get("brf_org_number")), None)
    if housing:
      rows.append((P.bare_label(labels["deductionHousingDesignation"]), housing))
    if apartment:
      rows.append((P.bare_label(labels["deductionApartmentNumber"]), apartment))
    if brf:
      rows.append((P.bare_label(labels["deductionBrfOrgNumber"]), brf))
    if has_gron_teknik:
      if len(gron_by_type) > 1:
        for idx, work in enumerate(gron_by_type):
          rows.append(
            (
              P.bare_label(labels["gronTeknikEligibleCost"]) if idx == 0 else "",
              f"{work['label']}: {P.format_pdf_currency(work['amount'], currency, lang)} {labels['inclVatSuffix']}",
            )
          )
      else:
        rows.append((P.bare_label(labels["gronTeknikEligibleCost"]), f"{P.format_pdf_currency(gron_eligible, currency, lang)} {labels['inclVatSuffix']}"))
      rows.append((P.bare_label(labels["gronTeknikOtherCost"]), f"{P.format_pdf_currency(gron_other, currency, lang)} {labels['inclVatSuffix']}"))
    lines: list[str] = []
    for i in items:
      if not i.get("deduction_type"):
        continue
      is_gron = i.get("deduction_type") == "gron_teknik"
      kind = labels["gronTeknikKind"] if is_gron else "ROT" if i.get("deduction_type") == "rot" else "RUT"
      work_text = (work_type_label(i.get("work_type")) or i.get("work_type")) if is_gron else i.get("work_type")
      work = f", {work_text}" if work_text else ""
      amount = P.format_pdf_currency(i.get("deduction_amount") if i.get("deduction_amount") is not None else 0, currency, lang)
      lines.append(f"{kind}{work}: {i.get('description')}, {amount}")
    deduction = {
      "title": labels["deductionInfoHeading"],
      "rows": rows,
      "labor_notice": None if has_gron_teknik else P.DEDUCTION_LABOR_ONLY_NOTICE,
      "lines": lines,
      "payout_notice": f"{P.GRON_TEKNIK_BASE_NOTICE} {labels['deductionPayoutNotice']}" if has_gron_teknik else labels["deductionPayoutNotice"],
      "may_split": not deduction_fits,
    }

  table_rows: list[dict[str, Any]] = []
  for item in items:
    if is_text_like_line(item):
      table_rows.append({"text": item.get("description") or " ", "keep": P.fits_on_one_page(item.get("description"), P.FULL_WIDTH_BOX_PT, row_line_cap)})
      continue
    discount = to_double(item.get("discount_percent") or 0)
    budget = f"{item.get('description') or ''}\n{labels['discountLine'](item.get('discount_percent'))}" if discount > 0 else item.get("description")
    table_rows.append(
      {
        "text": None,
        # Blank for a row that is not from an article.
        "article_number": _trim(item.get("article_number")),
        "description": item.get("description") or "",
        "discount": labels["discountLine"](item.get("discount_percent")) if not is_delivery_note and discount > 0 else None,
        "qty": f"{P.format_pdf_quantity(item.get('quantity'), lang)} {P.unit_label(item.get('unit'), lang, item.get('quantity'))}",
        "price": P.format_pdf_amount(item.get("unit_price"), lang),
        "vat": f"{_num_text(item.get('vat_rate') if item.get('vat_rate') is not None else 0)}%",
        "total": P.format_pdf_amount(item.get("line_total"), lang),
        # The row's own figures with its VAT; the totals below are the stored ones, never a sum of these.
        "price_incl_vat": P.format_pdf_amount(unit_price_incl_vat(item), lang) if show_incl_vat_columns else None,
        "total_incl_vat": P.format_pdf_amount(line_incl_vat(item), lang) if show_incl_vat_columns else None,
        "keep": P.fits_on_one_page(budget, P.DESCRIPTION_COLUMN_PT, row_line_cap),
      }
    )

  note = invoice.get("notes")
  note_view = None
  if note:
    note_view = {
      "keep": P.fits_on_one_page(note, P.FULL_WIDTH_BOX_PT, note_line_cap),
      "paragraphs": [{"text": p, "keep": P.fits_on_one_page(p, P.FULL_WIDTH_BOX_PT, note_line_cap)} for p in P.split_paragraphs(note)],
    }

  totals: list[dict[str, Any]] | None = None
  sek_rows: list[tuple[str, str]] = []
  grand_total: tuple[str, str] | None = None
  if not is_delivery_note:
    totals = [{"label": P.bare_label(labels["subtotal"]), "value": P.format_pdf_amount(invoice.get("subtotal"), lang)}]
    if len(vat_by_rate) > 1:
      for rate, group in sorted(vat_by_rate.items(), key=lambda kv: -kv[0]):
        totals.append({"label": P.bare_label(labels["net"](rate)), "value": P.format_pdf_amount(group["base"], lang)})
        if group["vat"] != 0:
          totals.append({"label": P.bare_label(labels["vatRow"](rate)), "value": P.format_pdf_amount(group["vat"], lang)})
    # Nor a rate on an outside_scope invoice without VAT: not a supply, so not even 0 %; its notice says why.
    elif not (vat_registered_false and invoice_vat_zero) and not (invoice.get("vat_treatment") == "outside_scope" and invoice_vat_zero):
      if invoice.get("vat_rate") is not None:
        rate_value: Any = invoice.get("vat_rate")
      else:
        rate_value = next(iter(vat_by_rate)) if len(vat_by_rate) == 1 else 0
      totals.append({"label": P.bare_label(labels["vatRow"](rate_value)), "value": P.format_pdf_amount(invoice.get("vat_amount"), lang)})
    if amount_to_pay.rounding["applies"]:
      totals.append({"label": P.bare_label(labels["rounding"]), "value": P.format_pdf_amount(amount_to_pay.rounding["rounding_delta"], lang)})
    if amount_to_pay.deduction_applies:
      totals.append({"label": P.bare_label(labels["totalInclVat"]), "value": P.format_pdf_amount(amount_to_pay.rounding["displayed"], lang)})
      totals.append(
        {
          "label": P.bare_label(labels["deductionRowGronTeknik"] if has_gron_teknik else labels["deductionRow"]),
          "value": P.format_pdf_amount(-abs(deduction_total), lang),
        }
      )
    grand_label = labels["toCredit"] if is_credit_note else labels["totalQuote"] if is_quote else labels["toPay"]
    grand_total = (P.bare_label(grand_label), P.format_pdf_currency(amount_to_pay.to_pay, currency, lang))
    total_sek = invoice.get("total_sek")
    if currency != "SEK" and total_sek:
      vat_sek = invoice.get("vat_amount_sek")
      if vat_sek is not None and to_double(vat_sek) != 0:
        rate = invoice.get("exchange_rate")
        sek_rows.append((P.bare_label(labels["vatInSek"](rate if rate is not None else "")), P.format_pdf_currency(vat_sek, "SEK", lang)))
      sek_rows.append((P.bare_label(labels["totalInSek"]), P.format_pdf_currency(total_sek, "SEK", lang)))

  meta_facts: list[tuple[str, str]] = []
  if is_quote:
    meta_facts.append((P.bare_label(labels["quoteDate"]), P.format_pdf_date(invoice.get("invoice_date") or "")))
    meta_facts.append((P.bare_label(labels["validUntil"]), P.format_pdf_date(invoice.get("valid_until") or invoice.get("due_date") or "")))
  else:
    meta_facts.append(
      (P.bare_label(labels["documentDate"] if is_delivery_note else labels["invoiceDate"]), P.format_pdf_date(invoice.get("invoice_date") or ""))
    )
    if not is_credit_note and not is_delivery_note:
      meta_facts.append((P.bare_label(labels["dueDate"]), P.format_pdf_date(invoice.get("due_date") or "")))
  if invoice.get("delivery_date") and invoice.get("delivery_date") != invoice.get("invoice_date"):
    meta_facts.append((P.bare_label(labels["deliveryDate"]), P.format_pdf_date(invoice["delivery_date"])))

  # Each address in its country's order (postal_address): "111 22 Stockholm", "Bellevue, WA 98006".
  seller_lines = format_postal_address(company, seller_country)
  buyer_lines = format_postal_address(
    customer, vat.get_country_name(customer["country"], lang) if customer.get("country") and customer.get("country") != "SE" else None
  )
  # Leveransadress (crm#1547): where the goods go, when not to the invoice address.
  delivery_lines = delivery_address_lines(
    invoice.get("delivery_address"), seller_country_code, lambda code: vat.get_country_name(code, lang), customer.get("country")
  )
  if customer.get("customer_type") != "individual" and customer.get("org_number"):
    buyer_lines.append(f"{P.bare_label(labels['orgNo'])} {customer['org_number']}")
  if customer.get("customer_type") != "individual" and customer.get("vat_number"):
    buyer_lines.append(f"{P.bare_label(labels['vat'])} {customer['vat_number']}")

  qr_svg_path = None
  if payment_area is not None and payment_area.slot is not None and payment_area.slot.kind == "qr" and payment_area.slot.qr is not None:
    if payment_area.slot.qr.vector is not None:
      qr_svg_path = qr_path_in_points(payment_area.slot.qr.vector)

  column_names = [
    *(["article_number"] if show_article_number_column else []),
    "description",
    "qty",
    *(["price"] if not is_delivery_note else []),
    *(["vat"] if not is_delivery_note and show_vat_column else []),
    *(["total"] if not is_delivery_note else []),
    *(["price", "total"] if show_incl_vat_columns else []),
  ]

  running_header = " · ".join(
    part for part in (company.get("company_name"), " ".join(p for p in (name, invoice.get("invoice_number")) if p), customer.get("name")) if part
  )

  return {
    "lang": lang,
    "wd": break_description_words,
    "wf": break_full_width_words,
    "wa": break_article_number_words,
    "title": title,
    "number_line": number_line,
    "branding": resolved,
    "font_stack": _font_stack(resolved.font_family),
    "line_pitch": _LINE_PITCH.get(resolved.font_family, 1.2),
    "custom_font": {"family": resolved.font_family, "src": props.custom_font_src} if props.custom_font_src else None,
    "header_text": header_text or None,
    "footer_text": footer_text or None,
    "logo_url": logo_url,
    "company_name": company.get("company_name"),
    "meta_facts": meta_facts,
    "credit_ref": labels["creditNoteRef"](props.original_invoice_number) if is_credit_note and props.original_invoice_number else None,
    "from_heading": labels["fromHeading"],
    "to_heading": labels["toHeading"],
    "seller_lines": seller_lines,
    "seller_email": company.get("email"),
    "our_reference": (labels["ourReference"], invoice["our_reference"]) if invoice.get("our_reference") else None,
    "customer_name": customer.get("name"),
    "buyer_lines": buyer_lines,
    "delivery_label": labels["deliveryAddress"],
    "delivery_lines": delivery_lines,
    "customer_number": f"{P.bare_label(labels['custNo'])} {customer['customer_number']}" if customer.get("customer_number") else None,
    "your_reference": (labels["yourReference"], invoice["your_reference"]) if invoice.get("your_reference") else None,
    "invoice_marking": (labels["invoiceMarking"], _trim(invoice["invoice_marking"])) if invoice.get("invoice_marking") else None,
    "stamp": stamp,
    "is_delivery_note": is_delivery_note,
    "show_vat_column": show_vat_column,
    "show_article_number_column": show_article_number_column,
    "show_incl_vat_columns": show_incl_vat_columns,
    "column_widths": _column_widths(column_names),
    "columns": {
      "article_number": labels["colArticleNumber"],
      "description": labels["colDescription"],
      "qty": labels["colQty"],
      "price": labels["colUnitPrice"],
      "vat": labels["colVat"],
      "total": labels["colTotal"],
      "price_incl_vat": labels["colUnitPriceInclVat"],
      "total_incl_vat": labels["colTotalInclVat"],
    },
    "rows": table_rows,
    "note": note_view,
    "deduction": deduction,
    "deduction_fits": deduction_fits,
    "totals": totals,
    "grand_total": grand_total,
    "sek_rows": sek_rows,
    "notices": notices,
    "fine_print": fine_print,
    "fine_print_place": fine_print_place,
    "fine_print_can_follow": fine_print_can_follow,
    "has_payment_area": has_payment_area,
    "payment_area": payment_area,
    "payment_area_amount": P.format_pdf_amount(payment_area.amount, lang) if payment_area else None,
    "qr_svg_path": qr_svg_path,
    "statutory_line": statutory_line,
    "running_header": running_header,
    "page_word": "Sida" if lang == "sv" else "Page",
    "of_word": "av" if lang == "sv" else "of",
    "draft_watermark": labels["draftWatermark"] if is_draft_marked else None,
    "geometry": {
      "margin": P.PAGE_MARGIN_PT,
      "padding_top": P.PAGE_PADDING_TOP_PT,
      "padding_bottom": P.PAGE_PADDING_BOTTOM_PT,
      "running_header": P.RUNNING_HEADER_HEIGHT_PT,
      "footer_bottom": P.FOOTER_BOTTOM_PT,
      "payment_area_height": P.PAYMENT_AREA_HEIGHT_PT,
      "payment_area_gap": P.PAYMENT_AREA_GAP_PT,
      "qr": P.PAYMENT_QR_PT,
      "logo_height": P.LOGO_SLOT_HEIGHT_PT,
      "logo_width": P.LOGO_SLOT_WIDTH_PT,
      "header_text_max": P.HEADER_TEXT_MAX_WIDTH_PT,
      "stamp_top": P.STAMP_TOP_PT,
    },
    "colors": {"ink": P.INK, "hairline": P.HAIRLINE, "outline": P.OUTLINE, "surface": P.SURFACE, "paid": P.STAMP_PAID_COLOR, "void": P.STAMP_VOID_COLOR},
    "watermark": {
      "size": P.DRAFT_WATERMARK_FONT_SIZE_PT,
      "opacity": P.DRAFT_WATERMARK_OPACITY,
      "color": P.DRAFT_WATERMARK_COLOR,
      "rotation": P.DRAFT_WATERMARK_ROTATION_DEG,
      "stamp_rotation": P.STATUS_STAMP_ROTATION_DEG,
    },
  }


# react-pdf's standard PDF fonts are not embedded files; WeasyPrint draws them with their metric-compatible system
# twins (Nimbus / Liberation), and the bundled families come from api/common/pdf/fonts.
_FONT_STACKS = {
  "Helvetica": '"Helvetica", "Nimbus Sans", "Liberation Sans", "Arial", sans-serif',
  "Times-Roman": '"Times", "Nimbus Roman", "Liberation Serif", "Times New Roman", serif',
  "Courier": '"Courier", "Nimbus Mono PS", "Liberation Mono", "Courier New", monospace',
  "Source Sans 3": '"Source Sans 3", sans-serif',
  "Source Serif 4": '"Source Serif 4", serif',
}


# react-pdf sets a line at the font's own pitch (ascent - descent + lineGap per pt), not CSS's `normal`: the pitches
# pdf/text-fit.ts lists for the built-in fonts, Helvetica's measured from react-pdf's own output.
_LINE_PITCH = {"Helvetica": 1.13, "Times-Roman": 1.12, "Courier": 1.13, "Source Sans 3": 1.326, "Source Serif 4": 1.371}


def _font_stack(family: str) -> str:
  return _FONT_STACKS.get(family, f'"{family}", "Helvetica", "Nimbus Sans", "Liberation Sans", sans-serif')


# The template's ids: WeasyPrint keeps the page each anchor lands on.
_SUMMARY_ANCHOR = "summary"
_PAYMENT_AREA_ANCHOR = "payment-area-reservation"


def _html(view: Mapping[str, Any]) -> str:
  from api.common.pdf.render import render_html

  return render_html(TEMPLATE_NAME, {"v": view}, [TEMPLATES_DIR])


def render_invoice_pdf_html(props: InvoicePdfProps) -> str:
  return _html(invoice_pdf_view(props))


def lay_out_invoice_pdf(props: InvoicePdfProps) -> tuple[Any, InvoicePdfPlacement]:
  """InvoicePDF(props) laid out (a weasyprint Document) and where its summary and payment area landed."""
  from api.common.pdf.render import lay_out_html

  view = invoice_pdf_view(props)
  document = lay_out_html(_html(view))

  def page_of(anchor: str) -> int | None:
    return next((number for number, page in enumerate(document.pages, 1) if anchor in page.anchors), None)

  return document, InvoicePdfPlacement(view["fine_print_can_follow"], page_of(_SUMMARY_ANCHOR), page_of(_PAYMENT_AREA_ANCHOR))


def lay_out_invoice_document(props: InvoicePdfProps) -> tuple[Any, int | None]:
  """renderInvoiceDocument (render-invoice-pdf.ts) up to the bytes: the document laid out with the payment area on the
  page the summary ends on, and that page when a second layout put it there.

  A long fine print, such as the statutory information an electricity invoice must carry, follows the summary and the
  payment area comes after it; when the two do not both fit on that page, the payment area landed on the next one. Then
  it is laid out once more with the payment area on the summary's page and the fine print starting on the page after.
  That layout is kept only when its payment area really is on the summary's page (the summary ended too low to leave
  room for it otherwise)."""
  document, first = lay_out_invoice_pdf(replace(props, payment_area_page=None))
  summary_page = first.summary_page
  if not first.fine_print_can_follow or summary_page is None or first.payment_area_page is None or first.payment_area_page <= summary_page:
    return document, None
  moved, second = lay_out_invoice_pdf(replace(props, payment_area_page=summary_page))
  return (moved, summary_page) if second.payment_area_page == summary_page else (document, None)


def render_invoice_pdf_document(props: InvoicePdfProps) -> bytes:
  """The one render path of an invoice PDF: its bytes. Synchronous and CPU-bound; callers run it off the loop."""
  document, _ = lay_out_invoice_document(props)
  return document.write_pdf()
