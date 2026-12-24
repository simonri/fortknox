"""The invoice PDF's pure parts (ported early by invoicing.api.01): src/lib/invoices/pdf/format.ts, pdf/geometry.ts,
pdf/labels.ts, pdf/text-fit.ts, pdf-glyph-widths.ts, branding-constants.ts, unit-labels.ts and the branding half of
pdf/styles.ts (brandingFromCompanySettings, resolveBranding and the overlay constants).

Amounts are the TS's doubles; text and numbers print exactly as Accounted printed them.
"""

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from api.common.format import intl_decimal
from api.common.js_json import js_number
from api.common.zod import js_trim
from api.invoices.vat_rules import (
  DOMESTIC_REVERSE_CHARGE_NOTICE,
  EXPORT_GOODS_NOTICE_SV,
  EXPORT_SERVICES_NOTICE_SV,
  LEGACY_EXPORT_NOTICE_SV,
  OUTSIDE_SCOPE_NOTICE_SV,
)
from api.money import to_double

type PdfLang = Literal["sv", "en"]

# ── pdf/format.ts ──


def format_pdf_amount(amount: Any, language: str = "sv") -> str:
  """ "18 563,00" in Swedish, "18,563.00" in English; U+2212 printed as the ASCII minus."""
  text = intl_decimal(amount, locale="en-US" if language == "en" else "sv-SE", minimum_fraction_digits=2, maximum_fraction_digits=2)
  return text.replace("\u2212", "-")


def format_pdf_quantity(quantity: Any, language: str = "sv") -> str:
  """A row's quantity: "1,5" in Swedish, "1.5" in English. Every stored decimal is kept (the document never rounds the
  quantity) and digits are not grouped; only the decimal separator follows the language."""
  if quantity is None:
    return ""
  text = quantity if isinstance(quantity, str) else js_number(to_double(quantity))
  return text if language == "en" else text.replace(".", ",", 1)


def format_pdf_currency(amount: Any, currency: str | None = "SEK", language: str = "sv") -> str:
  return f"{format_pdf_amount(amount, language)} {'SEK' if currency is None else currency}"


def format_pdf_date(value: str) -> str:
  return value[:10]


_TRAILING_COLON = re.compile(r":\s*$")


def bare_label(label: str) -> str:
  return _TRAILING_COLON.sub("", label, count=1)


# ── pdf/geometry.ts ──

A4_WIDTH_PT = 595.28
A4_HEIGHT_PT = 841.89
PAGE_MARGIN_PT = 40
RUNNING_HEADER_HEIGHT_PT = 28
PAGE_PADDING_TOP_PT = PAGE_MARGIN_PT + RUNNING_HEADER_HEIGHT_PT
FOOTER_BOTTOM_PT = 24
FOOTER_HEIGHT_PT = 42
FOOTER_GAP_PT = 12
PAGE_PADDING_BOTTOM_PT = FOOTER_BOTTOM_PT + FOOTER_HEIGHT_PT + FOOTER_GAP_PT
PAYMENT_AREA_HEIGHT_PT = 150
PAYMENT_AREA_GAP_PT = 16
TABLE_HEADER_HEIGHT_PT = 20
USABLE_PAGE_HEIGHT_PT = A4_HEIGHT_PT - PAGE_PADDING_TOP_PT - PAGE_PADDING_BOTTOM_PT - TABLE_HEADER_HEIGHT_PT
LOGO_SLOT_HEIGHT_PT = 60
LOGO_SLOT_WIDTH_PT = 220
PAYMENT_QR_PT = 96

# ── branding-constants.ts ──

LOGO_UPLOAD_MAX_MB = 10
LOGO_UPLOAD_MAX_BYTES = LOGO_UPLOAD_MAX_MB * 1024 * 1024
INVOICE_FONT_FAMILIES = ("Helvetica", "Times-Roman", "Courier", "Source Sans 3", "Source Serif 4", "Custom")
STANDARD_PDF_FONT_FAMILIES = ("Helvetica", "Times-Roman", "Courier")
BUNDLED_INVOICE_FONT_FAMILIES = ("Source Sans 3", "Source Serif 4")
CUSTOM_INVOICE_FONT_FAMILY = "Custom"
INVOICE_FONT_UPLOAD_MAX_MB = 5
INVOICE_FONT_UPLOAD_MAX_BYTES = INVOICE_FONT_UPLOAD_MAX_MB * 1024 * 1024

# pdf-fonts.ts: the family name a company's uploaded font is registered under.
CUSTOM_INVOICE_FONT_RENDER_PREFIX = "InvoiceCustom-"

# ── pdf/labels.ts ──


def _sv_page_of(page: int, total: int) -> str:
  return f"Sida {page} av {total}"


def _en_page_of(page: int, total: int) -> str:
  return f"Page {page} of {total}"


def _js_num(value: Any) -> str:
  """A number interpolated into a template literal (String(n))."""
  from api.common.js_json import js_number

  if isinstance(value, str):
    return value
  return js_number(float(value))


PDF_LABELS: dict[str, dict[str, Any]] = {
  "sv": {
    "titleInvoice": "FAKTURA",
    "titleCreditNote": "KREDITFAKTURA",
    "titleProforma": "PROFORMAFAKTURA",
    "titleQuote": "OFFERT",
    "titleDeliveryNote": "FÖLJESEDEL",
    "titlePreview": "FÖRHANDSGRANSKNING",
    "nameInvoice": "Faktura",
    "nameCreditNote": "Kreditfaktura",
    "nameProforma": "Proformafaktura",
    "nameQuote": "Offert",
    "nameDeliveryNote": "Följesedel",
    "numberPrefix": "Nr",
    "pageOf": _sv_page_of,
    "stampPaid": "BETALD",
    "stampCancelled": "MAKULERAD",
    "stampCredited": "KREDITERAD",
    "draftWatermark": "UTKAST",
    "creditNoteRef": lambda n: f"Denna kreditfaktura avser och krediterar faktura nr {n}",
    "fromHeading": "Från",
    "toHeading": "Till",
    "invoiceDate": "Fakturadatum:",
    "documentDate": "Datum:",
    "dueDate": "Förfallodatum:",
    "quoteDate": "Offertdatum:",
    "validUntil": "Giltig till:",
    "deliveryDate": "Leveransdatum:",
    "yourReference": "Er referens:",
    "ourReference": "Vår referens:",
    "invoiceMarking": "Märkning:",
    "deliveryAddress": "Leveransadress:",
    "custNo": "Kundnr:",
    "orgNo": "Org.nr:",
    "vat": "VAT:",
    "colArticleNumber": "Art.nr",
    "colDescription": "Beskrivning",
    "colQty": "Antal",
    "colUnitPrice": "à-pris",
    "colVat": "Moms",
    "colTotal": "Belopp",
    # After the ex-VAT columns on a document to a private person (incl_vat_columns_shown): the same figures with the
    # row's VAT.
    "colUnitPriceInclVat": "à-pris\ninkl. moms",
    "colTotalInclVat": "Belopp\ninkl. moms",
    "discountLine": lambda percent: f"Rabatt {_js_num(percent)} %",
    "subtotal": "Delsumma:",
    "net": lambda rate: f"Netto {_js_num(rate)}%:",
    "vatRow": lambda rate: f"Moms {_js_num(rate)}%:",
    "rounding": "Öresavrundning:",
    "deductionRow": "Skattereduktion ROT/RUT:",
    "deductionInfoHeading": "Underlag för skattereduktion",
    "deductionPersonnummer": "Personnummer:",
    "deductionHousingDesignation": "Fastighetsbeteckning:",
    "deductionApartmentNumber": "Lägenhetsnummer:",
    "deductionWorkType": "Arbete:",
    "deductionLaborHours": "Arbetstimmar:",
    "deductionPayoutNotice": "Säljaren begär utbetalningen från Skatteverket när köparen har betalat sin del (fakturamodellen).",
    "deductionRowGronTeknik": "Skattereduktion grön teknik:",
    "totalInclVat": "Totalt inkl. moms:",
    "deductionBrfOrgNumber": "Bostadsrättsföreningens org.nr:",
    "gronTeknikKind": "Grön teknik",
    "gronTeknikEligibleCost": "Arbete och material:",
    "gronTeknikOtherCost": "Övriga kostnader:",
    "inclVatSuffix": "inkl. moms",
    "toCredit": "Att kreditera:",
    "toPay": "Att betala:",
    "totalQuote": "Summa:",
    "vatInSek": lambda rate: f"Moms i SEK (kurs {_js_num(rate)}):",
    "totalInSek": "Totalt i SEK:",
    "proformaNotice": "Detta är en proformafaktura och utgör ingen betalningsanmodan.",
    "quoteNotice": "Detta är en offert och utgör ingen faktura eller betalningsanmodan.",
    "exemptNotice": "Undantag från skatteplikt, ML 10 kap.",
    "exportServicesNotice": EXPORT_SERVICES_NOTICE_SV,
    "exportGoodsNotice": EXPORT_GOODS_NOTICE_SV,
    "legacyExportNotice": LEGACY_EXPORT_NOTICE_SV,
    "domesticReverseChargeNotice": DOMESTIC_REVERSE_CHARGE_NOTICE,
    "outsideScopeNotice": OUTSIDE_SCOPE_NOTICE_SV,
    "notVatRegisteredNotice": "Företaget är inte momsregistrerat. Mervärdesskatt redovisas ej.",
    "orgNoLong": "Org.nr:",
    # Säte of a legal person (seller_registered_office, crm#1604).
    "registeredOffice": "Säte:",
    "vatRegNo": "Momsreg.nr:",
    "fSkatt": "Godkänd för F-skatt",
  },
  "en": {
    "titleInvoice": "INVOICE",
    "titleCreditNote": "CREDIT NOTE",
    "titleProforma": "PROFORMA INVOICE",
    "titleQuote": "QUOTE",
    "titleDeliveryNote": "DELIVERY NOTE",
    "titlePreview": "PREVIEW",
    "nameInvoice": "Invoice",
    "nameCreditNote": "Credit note",
    "nameProforma": "Proforma invoice",
    "nameQuote": "Quote",
    "nameDeliveryNote": "Delivery note",
    "numberPrefix": "No.",
    "pageOf": _en_page_of,
    "stampPaid": "PAID",
    "stampCancelled": "VOID",
    "stampCredited": "CREDITED",
    "draftWatermark": "DRAFT",
    "creditNoteRef": lambda n: f"This credit note credits invoice no. {n}",
    "fromHeading": "From",
    "toHeading": "To",
    "invoiceDate": "Invoice date:",
    "documentDate": "Date:",
    "dueDate": "Due date:",
    "quoteDate": "Quote date:",
    "validUntil": "Valid until:",
    "deliveryDate": "Delivery date:",
    "yourReference": "Your reference:",
    "ourReference": "Our reference:",
    "invoiceMarking": "Buyer reference:",
    "deliveryAddress": "Delivery address:",
    "custNo": "Customer no.:",
    "orgNo": "Reg. no.:",
    "vat": "VAT:",
    "colArticleNumber": "Item no.",
    "colDescription": "Description",
    "colQty": "Qty",
    "colUnitPrice": "Unit price",
    "colVat": "VAT",
    "colTotal": "Amount",
    "colUnitPriceInclVat": "Unit price\nincl. VAT",
    "colTotalInclVat": "Amount\nincl. VAT",
    "discountLine": lambda percent: f"Discount {_js_num(percent)}%",
    "subtotal": "Subtotal:",
    "net": lambda rate: f"Net {_js_num(rate)}%:",
    "vatRow": lambda rate: f"VAT {_js_num(rate)}%:",
    "rounding": "Rounding:",
    "deductionRow": "ROT/RUT tax reduction:",
    "deductionInfoHeading": "Tax reduction details",
    "deductionPersonnummer": "Personnummer:",
    "deductionHousingDesignation": "Property designation:",
    "deductionApartmentNumber": "Apartment number:",
    "deductionWorkType": "Service type:",
    "deductionLaborHours": "Labor hours:",
    "deductionPayoutNotice": "The seller requests the payout from Skatteverket once the customer has paid their share (fakturamodellen).",
    "deductionRowGronTeknik": "Green technology tax reduction:",
    "totalInclVat": "Total incl. VAT:",
    "deductionBrfOrgNumber": "Housing cooperative org. no.:",
    "gronTeknikKind": "Green technology",
    "gronTeknikEligibleCost": "Labor and material:",
    "gronTeknikOtherCost": "Other costs:",
    "inclVatSuffix": "incl. VAT",
    "toCredit": "To credit:",
    "toPay": "Total due:",
    "totalQuote": "Total:",
    "vatInSek": lambda rate: f"VAT in SEK (rate {_js_num(rate)}):",
    "totalInSek": "Total in SEK:",
    "proformaNotice": "This is a proforma invoice and is not a request for payment.",
    "quoteNotice": "This is a quote and is not an invoice or a request for payment.",
    "exemptNotice": "Exempt from VAT (ML 10 kap., Swedish VAT Act).",
    "exportServicesNotice": "Service supplied outside Sweden, not subject to Swedish VAT (ML 6 kap. 33 §, Swedish VAT Act).",
    "exportGoodsNotice": "Export outside the EU, exempt from Swedish VAT (ML 10 kap. 64 §, Swedish VAT Act).",
    "legacyExportNotice": "Sale outside the EU, exempt from Swedish VAT (ML 10 kap., Swedish VAT Act).",
    "domesticReverseChargeNotice": "Reverse charge, construction services: the buyer accounts for the VAT (ML 16 kap. 13 §, Swedish VAT Act).",
    "outsideScopeNotice": "Outside the scope of Swedish VAT: no supply in Sweden.",
    "notVatRegisteredNotice": "The seller is not VAT-registered. No VAT is charged on this invoice.",
    "orgNoLong": "Reg. no.:",
    "registeredOffice": "Registered office:",
    "vatRegNo": "VAT reg. no.:",
    "fSkatt": "Approved for F-tax (Godkänd för F-skatt)",
  },
}


def localize_vat_notice(text: str, lang: str) -> str:
  if text == EXPORT_SERVICES_NOTICE_SV:
    return PDF_LABELS[lang]["exportServicesNotice"]
  if text == EXPORT_GOODS_NOTICE_SV:
    return PDF_LABELS[lang]["exportGoodsNotice"]
  if text == LEGACY_EXPORT_NOTICE_SV:
    return PDF_LABELS[lang]["legacyExportNotice"]
  if text == DOMESTIC_REVERSE_CHARGE_NOTICE:
    return PDF_LABELS[lang]["domesticReverseChargeNotice"]
  if text == OUTSIDE_SCOPE_NOTICE_SV:
    return PDF_LABELS[lang]["outsideScopeNotice"]
  return text


DEDUCTION_LABOR_ONLY_NOTICE = "Endast arbetskostnad har inkluderats i underlaget för ROT/RUT-avdrag enligt Skatteverkets fakturamodell."
GRON_TEKNIK_BASE_NOTICE = "Skattereduktionen för grön teknik räknas på arbete och material för installationen, inklusive moms; övriga kostnader ingår inte."

# ── unit-labels.ts ──

_EN_UNIT_LABELS = {"st": "pcs", "tim": "h", "dag": "day", "månad": "month", "mån": "month", "vecka": "week", "år": "year", "kvm": "m2"}


# Written-out units as (singular, plural), in the language of the word itself (an imported "piece" on a Swedish invoice is
# still an English word). Words that are the same in both numbers (år, meter, kilometer, ord) are not here.
_WORD_FORMS = (
  ("dag", "dagar"),
  ("månad", "månader"),
  ("vecka", "veckor"),
  ("timme", "timmar"),
  ("day", "days"),
  ("month", "months"),
  ("week", "weeks"),
  ("year", "years"),
  ("hour", "hours"),
  ("piece", "pieces"),
)
_FORMS_BY_WORD = {word: forms for forms in _WORD_FORMS for word in forms}


def _inflect(label: str, quantity: Any) -> str:
  """Singular for exactly one (or minus one on a credit note), plural otherwise, 0 and 1,5 included ("0 dagar", "1.5
  days"). A leading capital is kept."""
  if quantity is None:
    return label
  word = js_trim(label)
  forms = _FORMS_BY_WORD.get(word.lower())
  if forms is None:
    return label
  inflected = forms[0] if abs(to_double(quantity)) == 1 else forms[1]
  return inflected[0].upper() + inflected[1:] if word[0] != word[0].lower() else inflected


def unit_label(unit: str | None, lang: str, quantity: Any = None) -> str:
  """The unit as a document in `lang` prints it beside `quantity` (crm#1480): a written-out word follows the quantity,
  an abbreviation (st, tim, mån, km, h, pcs) never does. Without a quantity the label is returned uninflected."""
  raw = unit or ""
  label = _EN_UNIT_LABELS.get(js_trim(raw).lower(), raw) if lang == "en" else raw
  return _inflect(label, quantity)


# ── pdf-glyph-widths.ts ──

# fmt: off
HELVETICA_WIDTHS: dict[int, int] = {
  32: 278, 33: 278, 34: 355, 35: 556, 36: 556, 37: 889, 38: 667, 39: 191, 40: 333, 41: 333, 42: 389, 43: 584,
  44: 278, 45: 333, 46: 278, 47: 278, 48: 556, 49: 556, 50: 556, 51: 556, 52: 556, 53: 556, 54: 556, 55: 556,
  56: 556, 57: 556, 58: 278, 59: 278, 60: 584, 61: 584, 62: 584, 63: 556, 64: 1015, 65: 667, 66: 667, 67: 722,
  68: 722, 69: 667, 70: 611, 71: 778, 72: 722, 73: 278, 74: 500, 75: 667, 76: 556, 77: 833, 78: 722, 79: 778,
  80: 667, 81: 778, 82: 722, 83: 667, 84: 611, 85: 722, 86: 667, 87: 944, 88: 667, 89: 667, 90: 611, 91: 278,
  92: 278, 93: 278, 94: 469, 95: 556, 96: 333, 97: 556, 98: 556, 99: 500, 100: 556, 101: 556, 102: 278, 103: 556,
  104: 556, 105: 222, 106: 222, 107: 500, 108: 222, 109: 833, 110: 556, 111: 556, 112: 556, 113: 556, 114: 333,
  115: 500, 116: 278, 117: 556, 118: 500, 119: 722, 120: 500, 121: 500, 122: 500, 123: 334, 124: 260, 125: 334,
  126: 584, 160: 278, 161: 333, 162: 556, 163: 556, 164: 556, 165: 556, 166: 260, 167: 556, 168: 333, 169: 737,
  170: 370, 171: 556, 172: 584, 174: 737, 175: 333, 176: 400, 177: 584, 178: 333, 179: 333, 180: 333, 181: 556,
  182: 537, 183: 278, 184: 333, 185: 333, 186: 365, 187: 556, 188: 834, 189: 834, 190: 834, 191: 611, 192: 667,
  193: 667, 194: 667, 195: 667, 196: 667, 197: 667, 198: 1000, 199: 722, 200: 667, 201: 667, 202: 667, 203: 667,
  204: 278, 205: 278, 206: 278, 207: 278, 208: 722, 209: 722, 210: 778, 211: 778, 212: 778, 213: 778, 214: 778,
  215: 584, 216: 778, 217: 722, 218: 722, 219: 722, 220: 722, 221: 667, 222: 667, 223: 611, 224: 556, 225: 556,
  226: 556, 227: 556, 228: 556, 229: 556, 230: 889, 231: 500, 232: 556, 233: 556, 234: 556, 235: 556, 236: 278,
  237: 278, 238: 278, 239: 278, 240: 556, 241: 556, 242: 556, 243: 556, 244: 556, 245: 556, 246: 556, 247: 584,
  248: 611, 249: 556, 250: 556, 251: 556, 252: 556, 253: 500, 254: 556, 255: 500, 338: 1000, 339: 944, 352: 667,
  353: 500, 376: 500, 381: 611, 382: 500, 8211: 556, 8212: 1000, 8216: 222, 8217: 222, 8220: 333, 8221: 333,
  8226: 350, 8230: 1000, 8240: 1000, 8364: 556, 8482: 1000,
}
# fmt: on

# ── pdf/text-fit.ts ──

_FONT_SIZE_PT = 10
_WIDTH_SAFETY_FACTOR = 1.1
_UNKNOWN_GLYPH_WIDTH = 1100


def approx_width_pt(word: str) -> float:
  """Iterates code points (`for (const ch of word)`); a lone surrogate counts as an unknown glyph."""
  units = 0
  for ch in word:
    units += HELVETICA_WIDTHS.get(ord(ch), _UNKNOWN_GLYPH_WIDTH)
  return (units / 1000) * _FONT_SIZE_PT * _WIDTH_SAFETY_FACTOR


DESCRIPTION_COLUMN_PT = 160
FULL_WIDTH_BOX_PT = 440
ARTICLE_NUMBER_COLUMN_PT = 36

_BREAK_AFTER_SEPARATOR = re.compile(r"(?<=[/\-.@_?&=:])")


def wrap_whole_words_within(budget_pt: float) -> Callable[[str], list[str]]:
  def wrap(word: str) -> list[str]:
    if approx_width_pt(word) <= budget_pt:
      return [word]
    parts: list[str] = []
    for piece in _BREAK_AFTER_SEPARATOR.split(word):
      chunk = ""
      chunk_width = 0.0
      for ch in piece:
        w = approx_width_pt(ch)
        if chunk and chunk_width + w > budget_pt:
          parts.append(chunk)
          chunk = ""
          chunk_width = 0.0
        chunk += ch
        chunk_width += w
      if chunk:
        parts.append(chunk)
    return parts

  return wrap


wrap_description_words = wrap_whole_words_within(DESCRIPTION_COLUMN_PT)
wrap_article_number_words = wrap_whole_words_within(ARTICLE_NUMBER_COLUMN_PT)
wrap_full_width_words = wrap_whole_words_within(FULL_WIDTH_BOX_PT)

BUILT_IN_FONT_LINE_PITCH = 1.4
BUILT_IN_FONT_ESTIMATE_ERROR = 1.35
COURIER_ESTIMATE_ERROR = 2.5
_UPLOADED_FONT_LINE_PITCH = 2
_UPLOADED_FONT_ESTIMATE_ERROR = 3

NOTICE_FONT_SIZE_PT = 9
NOTE_BOX_MARGIN_TOP_PT = 12
NOTE_BOX_PADDING_PT = 10
NOTICE_BOX_CHROME_PT = NOTE_BOX_MARGIN_TOP_PT + 2 * NOTE_BOX_PADDING_PT
TABLE_ROW_FONT_SIZE_PT = 9
TABLE_ROW_PADDING_PT = 5
TABLE_ROW_RULE_PT = 0.5
TABLE_ROW_CHROME_PT = 2 * TABLE_ROW_PADDING_PT + TABLE_ROW_RULE_PT


def keep_together_line_cap(font_family: str, font_size_pt: float, chrome_pt: float) -> int:
  uploaded = font_family.startswith(CUSTOM_INVOICE_FONT_RENDER_PREFIX)
  pitch = _UPLOADED_FONT_LINE_PITCH if uploaded else BUILT_IN_FONT_LINE_PITCH
  if uploaded:
    error: float = _UPLOADED_FONT_ESTIMATE_ERROR
  elif font_family == "Courier":
    error = COURIER_ESTIMATE_ERROR
  else:
    error = BUILT_IN_FONT_ESTIMATE_ERROR
  return math.floor((USABLE_PAGE_HEIGHT_PT - chrome_pt) / (font_size_pt * pitch * error))


MAX_KEEP_TOGETHER_LINES = 12

# How long the fine print (the payment terms, 8pt across the page) may be and still travel as one unit with the payment
# area's reservation, or with the summary when there is none, so it is never stranded alone on a page (crm#242). Past
# this it is ordinary text that follows the summary and may break across pages, while the reservation stays one unit of
# its own (crm#1787): a long text, such as the statutory information an electricity invoice must carry, otherwise dragged
# the whole unit to a fresh page and left the page above it mostly empty. Counted with estimate_lines at
# FULL_WIDTH_BOX_PT, which overstates 8pt text: 4 estimated lines come to two or three printed ones.
FINE_PRINT_KEEP_TOGETHER_LINES = 4

# JS \s: the ECMAScript WhiteSpace and LineTerminator sets.
_JS_WS = "\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_JS_WS_RUN = re.compile(f"[{_JS_WS}]+")


def estimate_lines(text: str, budget_pt: float) -> int:
  lines = 0
  for line in text.split("\n"):
    chunk_lines = 0
    flowing_width = 0.0
    for word in _JS_WS_RUN.split(line):
      if not word:
        continue
      width = approx_width_pt(word)
      if width > budget_pt:
        chunk_lines += math.ceil(width / budget_pt)
      else:
        flowing_width += width + 4
    flowing_lines = math.ceil(flowing_width / budget_pt)
    lines += chunk_lines + max(1 if chunk_lines == 0 else 0, flowing_lines)
  return lines


def fits_on_one_page(text: str | None, budget_pt: float, max_lines: int) -> bool:
  if not text:
    return True
  return estimate_lines(text, budget_pt) <= max_lines


_NOT_NEWLINE_WS = _JS_WS.replace("\n", "")


def split_paragraphs(text: str) -> list[str]:
  """`text.split(/(?<=\\n[^\\S\\n]*\\n)(?=[^\\n]*\\S)/)`: JS lookbehind is variable-length, so the split points are
  found by scanning rather than by Python's fixed-width lookbehind."""
  points: list[int] = []
  for i in range(1, len(text)):
    if text[i - 1] != "\n":
      continue
    j = i - 2
    while j >= 0 and text[j] != "\n" and re.match(f"[{_NOT_NEWLINE_WS}]", text[j]):
      j -= 1
    if j < 0 or text[j] != "\n":
      continue
    rest = text[i:]
    first_line = rest.split("\n", 1)[0]
    if re.search(f"[^{_JS_WS}]", first_line):
      points.append(i)
  out: list[str] = []
  start = 0
  for p in points:
    out.append(text[start:p])
    start = p
  out.append(text[start:])
  return out


HEADING_MIN_PRESENCE_AHEAD = 40

# ── pdf/styles.ts: branding ──

DRAFT_WATERMARK_FONT_SIZE_PT = 96
DRAFT_WATERMARK_OPACITY = 0.3
DRAFT_WATERMARK_COLOR = "#4b5563"
DRAFT_WATERMARK_ROTATION_DEG = -35
STATUS_STAMP_ROTATION_DEG = -4
STAMP_TOP_PT = 44
STATUS_STAMP_RESERVE_PT = 200
CONTENT_WIDTH_PT = A4_WIDTH_PT - 2 * PAGE_MARGIN_PT
HEADER_TEXT_MAX_WIDTH_PT = math.floor(CONTENT_WIDTH_PT - STATUS_STAMP_RESERVE_PT)
STAMP_PAID_COLOR = "#2e6b4f"
STAMP_VOID_COLOR = "#a12a2a"
INK = "#1a1a1a"
HAIRLINE = "#e2e2df"
OUTLINE = "#d6d6d2"
SURFACE = "#f5f5f2"


@dataclass(frozen=True, slots=True)
class InvoiceBranding:
  primary_color: str | None = None
  accent_color: str | None = None
  font_family: str | None = None
  header_text: str | None = None
  footer_text: str | None = None


@dataclass(frozen=True, slots=True)
class ResolvedBranding:
  primary_color: str
  accent_color: str
  font_family: str


_ALLOWED_FONTS = frozenset((*STANDARD_PDF_FONT_FAMILIES, *BUNDLED_INVOICE_FONT_FAMILIES))

# branding-constants.ts: the invoice colours' column defaults, the #RRGGBB format the colour CHECKs enforce (a JS regex
# source) and the lengths of the company's header and footer line that the settings save accepts. The PDF, the settings
# schema and Inställningar > Fakturor agree on them.
DEFAULT_INVOICE_PRIMARY_COLOR = "#1a1a1a"
DEFAULT_INVOICE_ACCENT_COLOR = "#666666"
DEFAULT_BRANDING = ResolvedBranding(primary_color=DEFAULT_INVOICE_PRIMARY_COLOR, accent_color=DEFAULT_INVOICE_ACCENT_COLOR, font_family="Helvetica")
INVOICE_COLOR_PATTERN = r"^#[0-9A-Fa-f]{6}$"
INVOICE_HEADER_TEXT_MAX_LENGTH = 200
INVOICE_FOOTER_TEXT_MAX_LENGTH = 500


def normalize_invoice_color(input_: str) -> str | None:
  """normalizeInvoiceColor: a colour typed as #RRGGBB, with or without the #, in the stored form (lower case); None for
  anything the column would refuse."""
  from api.common.zod import compile_js_regex, js_trim

  trimmed = js_trim(input_)
  hex_ = trimmed if trimmed.startswith("#") else f"#{trimmed}"
  return hex_.lower() if compile_js_regex(INVOICE_COLOR_PATTERN).search(hex_) else None


def branding_from_company_settings(company: Mapping[str, Any]) -> InvoiceBranding:
  return InvoiceBranding(
    primary_color=company.get("invoice_primary_color"),
    accent_color=company.get("invoice_accent_color"),
    font_family=company.get("invoice_font_family"),
    header_text=company.get("invoice_header_text"),
    footer_text=company.get("invoice_footer_text"),
  )


def resolve_branding(branding: InvoiceBranding | None) -> ResolvedBranding:
  if branding is None:
    return DEFAULT_BRANDING
  family = branding.font_family
  font_family = family if family and (family in _ALLOWED_FONTS or family.startswith(CUSTOM_INVOICE_FONT_RENDER_PREFIX)) else DEFAULT_BRANDING.font_family
  return ResolvedBranding(
    primary_color=branding.primary_color or DEFAULT_BRANDING.primary_color,
    accent_color=branding.accent_color or DEFAULT_BRANDING.accent_color,
    font_family=font_family,
  )
