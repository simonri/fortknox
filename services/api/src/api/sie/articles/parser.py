"""Article register files (Excel or CSV) as rows (port of src/lib/import/articles/parser.ts)."""

import re
from decimal import Decimal
from typing import Literal

from api.common.zod import js_trim
from api.invoices.rot_rut_rules import deduction_type_for_work_type, normalize_housework_type
from api.money import parse_swedish_amount
from api.sie.articles.column_detector import detect_article_columns
from api.sie.articles.types import DetectedArticleColumns, ParsedArticleRow, ParsedArticlesFile
from api.sie.notices import ImportNotice, make_notice
from api.sie.shared.column_utils import cell_or_null
from api.sie.shared.workbook_reader import read_best_sheet

_VALID_VAT_RATES = (0, 6, 12, 25)
_GOODS = frozenset({"vara", "varor", "produkt", "product", "goods", "artikel", "lagervara", "stock"})
_INCL_VAT_HEADER = re.compile(r"brutto|inkl|incl|gross", re.IGNORECASE)
_LEADING_NUMBER = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_TOO_FEW_ROWS = "Filen innehåller för få rader."
_NO_ARTICLES = "Inga giltiga artiklar hittades. Kontrollera att namn-/benämningskolumnen är korrekt mappad."

_NO_COLUMNS: DetectedArticleColumns = {
  "name_col": 0,
  "article_number_col": None,
  "name_en_col": None,
  "type_col": None,
  "unit_col": None,
  "price_col": None,
  "currency_col": None,
  "vat_rate_col": None,
  "revenue_account_col": None,
  "cost_price_col": None,
  "ean_col": None,
  "housework_type_col": None,
  "notes_col": None,
  "confidence": 0,
}


def _amount(value: str) -> Decimal:
  """A price cell; one that cannot be read is 0."""
  parsed = parse_swedish_amount(value)
  return Decimal(0) if parsed is None else parsed


def _vat_rate(raw: str | None) -> tuple[int, bool]:
  """normalizeVatRate: a VAT cell as one of 0, 6, 12 and 25, and whether that is a guess: "25%", "25" and "0,25" are not,
  a Fortnox `momskod` ("MP1", read as 25) or an unsupported percentage (the nearest rate) is."""
  if not raw:
    return 25, False
  cleaned = re.sub("[\\s\ufeff]", "", raw.replace("%", ""))
  cleaned = re.sub(r"\.(?=[0-9]{3})", "", cleaned).replace(",", ".", 1)
  match = _LEADING_NUMBER.match(cleaned)
  if match is None:
    return 25, True
  rate = float(match.group(0))
  if 0 < rate < 1:
    rate *= 100
  snapped = min(_VALID_VAT_RATES, key=lambda valid: abs(rate - valid))
  # Math.round: a half goes up.
  return snapped, not any(valid - 0.5 <= rate < valid + 0.5 for valid in _VALID_VAT_RATES)


def _article_type(value: str | None) -> Literal["vara", "tjanst"]:
  return "vara" if value and js_trim(value.lower()) in _GOODS else "tjanst"


def _rows(count: int) -> str:
  return f"{count} rad{'' if count == 1 else 'er'}"


def parse_articles_file(data: bytes, filename: str, column_overrides: DetectedArticleColumns | None = None) -> ParsedArticlesFile:
  """parseArticlesFile. Prices are read as excluding VAT, what the register stores; a price header that looks like it
  includes VAT gives a warning, never a silent conversion."""
  best = read_best_sheet(data, filename)
  if len(best.rows) < 2:
    return {
      "filename": filename,
      "sheet_name": best.sheet_name,
      "total_rows": 0,
      "detected_columns": column_overrides or _NO_COLUMNS,
      "headers": best.rows[0] if best.rows else [],
      "preview_rows": [],
      "rows": [],
      "warnings": [_TOO_FEW_ROWS],
      "notices": [make_notice("legacy", "notice", {"text": _TOO_FEW_ROWS})],
    }

  headers, *data_rows = best.rows
  columns = column_overrides or detect_article_columns(headers)
  warnings: list[str] = []
  notices: list[ImportNotice] = []

  price_col = columns["price_col"]
  price_header = headers[price_col] if price_col is not None and price_col < len(headers) else ""
  if _INCL_VAT_HEADER.search(price_header):
    warnings.append(f'Priskolumnen "{price_header}" verkar vara inkl. moms: priser importeras som exkl. moms. Kontrollera värdena.')
    notices.append(make_notice("articles_price_incl_vat", "action", {"header": price_header}))

  rows: list[ParsedArticleRow] = []
  adjusted_rates = dropped_accounts = dropped_currencies = dropped_housework = dropped_goods_housework = 0

  for i, source in enumerate(data_rows):

    def cell(column: int | None, source: list[str] = source) -> str | None:
      return cell_or_null(source[column]) if column is not None and column < len(source) else None

    name = cell(columns["name_col"])
    if not name:
      continue

    kind = _article_type(cell(columns["type_col"]))
    price_cell = cell(price_col)
    price = _amount(price_cell) if price_cell is not None else Decimal(0)

    # The execute route checks a well-formed code against the currencies table.
    currency = cell(columns.get("currency_col"))
    if currency is not None:
      currency = currency.upper()
      if not re.fullmatch(r"[A-Z]{3}", currency):
        currency = None
        dropped_currencies += 1

    vat_rate, vat_rate_adjusted = _vat_rate(cell(columns["vat_rate_col"]))
    adjusted_rates += vat_rate_adjusted

    # The execute route checks a class 1-3 account against the chart.
    revenue_account = cell(columns["revenue_account_col"])
    if revenue_account is not None:
      revenue_account = re.sub("[\\s\ufeff]", "", revenue_account)
      if not re.fullmatch(r"[123][0-9]{3}", revenue_account):
        revenue_account = None
        dropped_accounts += 1

    cost_cell = cell(columns["cost_price_col"])
    cost_price = _amount(cost_cell) if cost_cell is not None else None

    # A yes/no "Rot" column ('0', '1', 'Ja') must not land as a value the invoice editor cannot read.
    housework_cell = cell(columns["housework_type_col"])
    housework_type = normalize_housework_type(housework_cell)
    if housework_cell is not None and housework_type is None:
      dropped_housework += 1
    # ROT and RUT are given on labour only (IL 67 kap. 11-19 §§), so goods keep no such flag; grön teknik is given on
    # labour and material, so goods keep an installation type.
    if housework_type is not None and kind == "vara" and deduction_type_for_work_type(housework_type) != "gron_teknik":
      housework_type = None
      dropped_goods_housework += 1

    validation_errors: list[str] = []
    if price < 0:
      validation_errors.append("Priset kan inte vara negativt")
    if cost_price is not None and cost_price < 0:
      validation_errors.append("Inköpspriset kan inte vara negativt")

    rows.append(
      {
        "row_index": i + 2,
        "name": name,
        "name_en": cell(columns["name_en_col"]),
        "article_number": cell(columns["article_number_col"]),
        "type": kind,
        "unit": cell(columns["unit_col"]) or "st",
        "price_excl_vat": price,
        "currency": currency,
        "vat_rate": vat_rate,
        "vat_rate_adjusted": vat_rate_adjusted,
        "revenue_account": revenue_account,
        "cost_price": cost_price,
        "ean": cell(columns["ean_col"]),
        "housework_type": housework_type,
        "notes": cell(columns["notes_col"]),
        "is_valid": not validation_errors,
        "validation_errors": validation_errors,
      }
    )

  if adjusted_rates:
    warnings.append(f"{_rows(adjusted_rates)} hade en momssats som avrundades till närmaste giltiga (0/6/12/25 %).")
    notices.append(make_notice("articles_vat_rounded", "notice", {"count": adjusted_rates}))
  if dropped_accounts:
    warnings.append(f"{_rows(dropped_accounts)} hade ett ogiltigt bokföringskonto (måste vara klass 1-3) som ignorerades.")
    notices.append(make_notice("articles_account_dropped", "notice", {"count": dropped_accounts}))
  if dropped_housework:
    warnings.append(
      f"{_rows(dropped_housework)} hade ett ROT/RUT-värde som inte är en arbetstyp (t.ex. 0/1/Ja) och som ignorerades: sätt arbetstyp på artikeln efteråt."
    )
    notices.append(make_notice("articles_housework_dropped", "notice", {"count": dropped_housework}))
  if dropped_goods_housework:
    warnings.append(
      f"{dropped_goods_housework} {'vara' if dropped_goods_housework == 1 else 'varor'} hade ett ROT/RUT-värde som ignorerades: "
      + "ROT och RUT gäller bara arbetskostnad. Är artikeln arbete, ändra typen till tjänst och sätt arbetstyp."
    )
    notices.append(make_notice("articles_housework_on_goods_dropped", "notice", {"count": dropped_goods_housework}))
  if dropped_currencies:
    warnings.append(f"{_rows(dropped_currencies)} hade en ogiltig valutakod (måste vara tre bokstäver, t.ex. EUR) som ignorerades: priset importeras som SEK.")
    notices.append(make_notice("articles_currency_dropped", "notice", {"count": dropped_currencies}))
  if not rows:
    warnings.append(_NO_ARTICLES)
    notices.append(make_notice("legacy", "notice", {"text": _NO_ARTICLES}))

  return {
    "filename": filename,
    "sheet_name": best.sheet_name,
    "total_rows": len(rows),
    "detected_columns": columns,
    "headers": headers,
    "preview_rows": data_rows[:5],
    "rows": rows,
    "warnings": warnings,
    "notices": notices,
  }
