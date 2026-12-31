"""A Kustom settlement report (the CSV the Kustom portal exports per payout) read into Orders-page rows (port of
src/lib/webshop-orders/kustom-settlement.ts, ported early by webshops.api.06).

Every SALE becomes an order and every RETURN a refund, through the same upsert_webshop_orders write the Zettle, Shopify and
WooCommerce feeds use. Nothing here books anything; the user books the rows from the Orders page, one verifikat per day like any
other store. Kustom has no API connection here, so the file is the feed. One report is one payout: a summary record
(total_sale_amount ... total_settlement_amount, payout_date, merchant_id), then one record per transaction (type, amount,
capture_date, order_id, capture_id or refund_id, ...).

Dates. A SALE is a capture: the merchant captures when the goods ship, so the capture is the delivery and the beskattningsgrundande
händelse (ML 2023:200 7 kap. 4 §), and its output VAT belongs to the period the delivery is booked in (7 kap. 14 §). The row's
paid_date, which the day booking dates its verifikat by, is therefore the capture's Swedish calendar day, not the payout day: a
sale captured on 30 November and paid out on 2 December is a November sale. Kustom writes its dates in UTC, so a capture date must
carry its time: a bare date is the UTC day, which near midnight is the wrong Swedish day and, on 31 December, the wrong year.

VAT. The default report has no VAT on the merchant's own sales; Kustom adds it per rate (tax_rate_N in basis points, tax_amount_N)
when consumer VAT is switched on. A file without those columns is refused: every row would need a guessed rate.

Held, never guessed. A sale is imported unbookable (is_paid false, its reason in payment_method_title) when its VAT does not add up
to its amount, when it went to a customer outside Sweden (the Orders page's country rules route Shopify rows only, so a Danish
order at 25 % would book as Swedish VAT), when it was paid in a shop (Kustom's in-person lines; the till's daily report covers
those), or when the shop's own feed already has the order. A refund row is bookable whatever its status, so such a return is
imported without a VAT split (bulk and day booking refuse it, the single dialog shows its lines to a person) or, when the sale
belongs to the till or the shop's feed, left out.

Left out on purpose: the payout itself and Kustom's fees. The payout lands as a bank row and is booked from there against 1686, as
for Zettle; the summary this returns gives the user the numbers for it. Whether the VAT Kustom charges on its fees is deductible is
not decided here.
"""

import math
import re
from collections.abc import Collection, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal, TypedDict

from api.common.csv_records import split_csv_records
from api.common.dates import today_iso_stockholm
from api.common.invariants.iso_date import is_sane_date_string
from api.common.js_json import js_to_number
from api.common.pdf.number_text import js_date_parse_ms
from api.common.shared_types import WebshopVatBreakdownLine
from api.common.zod import js_trim
from api.money import equal_ore, from_double, infer_decimal_mark, parse_swedish_amount, round_ore, sum_ore, to_double
from api.webshop_orders.types import WebshopOrderUpsert

_CONSUMER_VAT_PAIRS = 4
"""Consumer VAT per rate comes in up to this many column pairs."""

_VAT_ROUNDING_PER_RATE = 0.02
"""How far the VAT of one rate may be off and still be rounding: two öre. Net is that VAT over the rate, so net + VAT misses the
amount by up to two öre times (1 + 1 / rate): 0.10 kr at 25 %, 0.19 kr at 12 %, 0.35 kr at 6 %. Anything above is a part of the
amount the report gives no VAT for (a gift card, a 0 % line), and the row is held."""

KUSTOM_SETTLEMENT_MAX_ROWS = 10_000
"""Sales and returns one report may hold: each row is looked up and written on upload, so the cap bounds one request's work."""

_COUNTRY_SWEDEN = "SE"

type KustomHoldReason = Literal["vat", "abroad", "in_store", "elsewhere"]
"""Why a row cannot be booked from the Orders page without a person."""

# Stored as the row's payment_method_title, which the Orders page shows.
_HOLD_TITLES: dict[KustomHoldReason, str] = {
  "vat": "Kustom: momsen i rapporten går inte ihop med beloppet, bokför manuellt",
  "abroad": "Kustom: levererad utanför Sverige, bokför manuellt",
  "in_store": "Kustom: köp i butik, bokför manuellt",
  "elsewhere": "Kustom: ordern finns redan från butiken, bokför inte två gånger",
}

_LEFT_OUT_REASONS: frozenset[KustomHoldReason] = frozenset({"in_store", "elsewhere"})
"""A return held for these reasons is not imported: its sale is booked elsewhere."""

type KustomSettlementRefusal = Literal[
  "KUSTOM_SETTLEMENT_NOT_RECOGNIZED",  # no summary or no transaction header
  "KUSTOM_SETTLEMENT_NO_CONSUMER_VAT",  # tax_rate_1 / tax_amount_1 is not in the file
  "KUSTOM_SETTLEMENT_ID_COLUMNS_MISSING",  # capture_id or refund_id is missing, so a row has no stable key
  "KUSTOM_SETTLEMENT_DUPLICATE_ROW",  # the same capture or refund twice in one file
  "KUSTOM_SETTLEMENT_AMOUNT_FORMAT",  # the portal's minor-units format, or a cell that is not an amount
  "KUSTOM_SETTLEMENT_DATE_FORMAT",  # a capture date without its time, or a date cell that is not ISO
  "KUSTOM_SETTLEMENT_TOTALS_MISMATCH",  # the transactions do not add up to the summary: a cut or edited file
  "KUSTOM_SETTLEMENT_CUT_SHORT",  # the file stops inside a quoted field or mid-record
  "KUSTOM_SETTLEMENT_TOO_MANY_ROWS",
]


class KustomPayout(TypedDict):
  """The payout as the summary states it, for booking the bank row by hand. The keys are the web's."""

  reference: str | None
  merchantId: str
  payoutDate: str | None
  currency: str
  sales: Decimal
  returns: Decimal
  reversals: Decimal
  """Reversed (disputed) purchases: not on the Orders page, booked by hand."""
  fees: Decimal
  """Kustom's fees excluding VAT (total_fee_amount)."""
  feeVat: Decimal
  """The VAT Kustom charges on its fees (total_tax_amount)."""
  holdback: Decimal
  """Held back from this payout: still owed by Kustom, not a cost."""
  release: Decimal
  """Released from earlier holdbacks."""
  other: Decimal
  """Everything else the payout nets in: corrections, charges, credits, debt."""
  settlement: Decimal
  """What Kustom pays out (total_settlement_amount)."""


class KustomLeftOut(TypedDict):
  count: int
  total: Decimal


@dataclass(frozen=True, slots=True)
class KustomSettlementReport:
  payout: KustomPayout
  rows: list[WebshopOrderUpsert]
  sales_held: int
  """SALE rows imported unbookable, each with its reason."""
  returns_held: int
  """RETURN rows imported without a VAT split: booked one at a time."""
  returns_left_out: KustomLeftOut
  """RETURN rows not imported because their sale is booked elsewhere."""


@dataclass(frozen=True, slots=True)
class KustomEntry:
  """One SALE or RETURN as read from the file, before it is held or not."""

  kind: Literal["sale", "return"]
  amount: Decimal
  vat: list[WebshopVatBreakdownLine] | None
  """None when the report gives no VAT for the row or it does not add up."""
  hold: KustomHoldReason | None
  """Held on what the file itself shows (in a shop, abroad); VAT is judged later."""
  row: WebshopOrderUpsert


@dataclass(frozen=True, slots=True)
class KustomSettlementFile:
  """A report as read, before it is compared with what the Orders page already has."""

  payout: KustomPayout
  entries: list[KustomEntry]


@dataclass(frozen=True, slots=True)
class KustomRefused:
  code: KustomSettlementRefusal


def kustom_capture_external_id(merchant_id: str, capture_id: str) -> str:
  """STORED-KEY FORMAT. Persisted to webshop_orders.external_id: changing it orphans every row imported before and lets the same
  file import twice."""
  return f"kustom_{merchant_id}_capture_{capture_id}"


def kustom_refund_external_id(merchant_id: str, refund_id: str) -> str:
  """STORED-KEY FORMAT, as kustom_capture_external_id."""
  return f"kustom_{merchant_id}_refund_{refund_id}"


def _detect_delimiter(text: str) -> str:
  """The delimiter of the first record: Kustom writes ; by default, a comma or tab when set so."""
  first_line = re.split(r"\r?\n", text, maxsplit=1)[0]
  best = max((";", ",", "\t"), key=first_line.count)
  return best if best in first_line else ";"


@dataclass(frozen=True, slots=True)
class _CsvRecord:
  """A record's cells by column name: one shared index per header and the row's own fields. Never a map per row: the header's width
  is the file's to choose, and a map per row makes the work columns times rows instead of the size of the file."""

  index: Mapping[str, int]
  fields: Sequence[str]

  def cell(self, name: str) -> str:
    at = self.index.get(name)
    return self.fields[at] if at is not None and at < len(self.fields) else ""


def _column_index(header: Sequence[str]) -> dict[str, int]:
  """Column positions by name; a name given twice is read from its last column."""
  return {name: i for i, name in enumerate(header)}


_ZONED = re.compile(r"(?:Z|[+-]\d{2}:?\d{2})\Z", re.ASCII)


def _swedish_day_of(value: str) -> str | None:
  """The Swedish calendar day of a Kustom timestamp. Kustom writes UTC, so a timestamp without an offset is read as UTC, never in
  the server's zone. None for anything but an ISO timestamp, a bare date included."""
  if value[10:11] != "T" or not is_sane_date_string(value[:10]):
    return None
  ms = js_date_parse_ms(value if _ZONED.search(value) else f"{value}Z")
  return None if ms is None else today_iso_stockholm(datetime.fromtimestamp(ms / 1000, UTC))


def _vat_breakdown_of(amount: Decimal, pairs: Sequence[tuple[float, Decimal]]) -> list[WebshopVatBreakdownLine] | None:
  """The row's VAT per rate, or None when the report gives none or it does not add up to the amount. Net per rate is the tax over
  the rate; the öre that rounding leaves goes to the largest bucket, so net + tax is the amount."""
  tax_by_rate: dict[float, Decimal] = {}
  for rate, tax in pairs:
    if tax == 0:
      continue
    if not rate > 0:
      return None
    tax_by_rate[rate] = sum_ore([tax_by_rate.get(rate, Decimal(0)), tax])
  if not tax_by_rate:
    return None

  buckets: list[WebshopVatBreakdownLine] = [
    {"rate": from_double(rate), "net": round_ore(to_double(tax) / (rate / 100)), "tax": tax} for rate, tax in tax_by_rate.items()
  ]
  buckets.sort(key=lambda b: b["net"], reverse=True)
  tolerance = sum_ore([_VAT_ROUNDING_PER_RATE * (1 + 100 / rate) for rate in tax_by_rate])
  remainder = round_ore(amount - sum_ore([part for b in buckets for part in (b["net"], b["tax"])]))
  if abs(remainder) > tolerance:
    return None
  buckets[0]["net"] = round_ore(buckets[0]["net"] + remainder)
  # An amount of a few öre or none at all can absorb the tolerance and leave VAT with no revenue under it: that is no sale to split.
  if buckets[0]["net"] <= 0:
    return None
  return sorted(buckets, key=lambda b: b["rate"], reverse=True)


def _final_row(parsed: KustomEntry, hold: KustomHoldReason | None) -> WebshopOrderUpsert:
  """The import row for a parsed sale or return, held for `hold` or bookable."""
  vat = parsed.vat
  tax = Decimal(0) if vat is None else sum_ore([b["tax"] for b in vat])
  if parsed.kind == "sale":
    # is_paid false keeps every booking door from posting a row whose accounts would be a guess; the title says why.
    bookable = hold is None and vat is not None
    title = _HOLD_TITLES[hold] if hold else _HOLD_TITLES["vat"] if vat is None else "Kustom"
    return {
      **parsed.row,
      "status": "paid" if bookable else "needs_review",
      "is_paid": bookable,
      "total_tax": tax,
      "vat_breakdown": vat or [],
      "payment_method_title": title,
    }
  # A refund's total is negative; its buckets are signed against the row, as the Shopify and WooCommerce refunds and
  # build_order_booking read them: a positive bucket reverses revenue and VAT. A held return keeps no split, so bulk and day
  # booking refuse it and the single dialog shows its lines.
  return {
    **parsed.row,
    "status": "refund",
    "is_paid": True,
    "total_tax": -tax if tax else tax,
    "vat_breakdown": (vat or []) if hold is None else [],
    "payment_method_title": _HOLD_TITLES[hold] if hold else "Kustom",
  }


def kustom_import(file: KustomSettlementFile, known_elsewhere: AbstractSet[str] = frozenset()) -> KustomSettlementReport:
  """The rows to import from a read report. A row whose order number the shop's own feed (WooCommerce, Shopify) already has on the
  Orders page is held as 'elsewhere': a shop selling through Kustom Checkout gets the same sale from its store and from the
  settlement report, and booking both doubles the revenue and the VAT.

  Booked elsewhere (the till, the shop feed) comes before every other reason, so a return whose sale is booked there is left out
  also when it shipped abroad or its VAT does not add up."""
  rows: list[WebshopOrderUpsert] = []
  held = {"sale": 0, "return": 0}
  left_out: list[Decimal] = []
  for entry in file.entries:
    hold: KustomHoldReason | None
    if entry.hold == "in_store":
      hold = "in_store"
    elif entry.row["order_number"] in known_elsewhere:
      hold = "elsewhere"
    else:
      hold = entry.hold or ("vat" if entry.vat is None else None)
    if entry.kind == "return" and hold in _LEFT_OUT_REASONS:
      left_out.append(entry.amount)
      continue
    if hold is not None:
      held[entry.kind] += 1
    rows.append(_final_row(entry, hold))
  return KustomSettlementReport(
    payout=file.payout,
    rows=rows,
    sales_held=held["sale"],
    returns_held=held["return"],
    returns_left_out={"count": len(left_out), "total": sum_ore(left_out)},
  )


_SUMMARY_COLUMNS = (
  "total_sale_amount",
  "total_return_amount",
  "total_reversal_amount",
  "total_fee_amount",
  "total_tax_amount",
  "total_holdback_amount",
  "total_release_amount",
  "total_settlement_amount",
)
_VAT_AMOUNT_COLUMNS = tuple(f"tax_amount_{i}" for i in range(1, _CONSUMER_VAT_PAIRS + 1))


class _Refusal(Exception):
  def __init__(self, code: KustomSettlementRefusal) -> None:
    super().__init__(code)
    self.code = code


def _find(records: Sequence[Collection[str]], *names: str) -> int:
  return next((i for i, record in enumerate(records) if all(name in record for name in names)), -1)


def parse_kustom_settlement_report(content: str) -> KustomSettlementFile | KustomRefused:
  """Read one Kustom settlement report. Pure: the caller asks the Orders page for the order numbers it already has
  (kustom_order_numbers), builds the rows with kustom_import, writes them with upsert_webshop_orders and shows the payout."""
  try:
    return _parse(content)
  except _Refusal as refusal:
    return KustomRefused(refusal.code)


def _parse(content: str) -> KustomSettlementFile:
  text = content.removeprefix("\ufeff")
  split = split_csv_records(text, _detect_delimiter(text))
  # A file that stops inside a quoted field was cut on its way down. The rows before the cut read fine, and the last one can lose a
  # column that holds it (the shipping country) while its amount still adds up.
  if split.unterminated:
    raise _Refusal("KUSTOM_SETTLEMENT_CUT_SHORT")
  records = [[js_trim(field) for field in record] for record in split.records]

  summary_at = _find(records, "total_settlement_amount")
  header_at = _find(records, "type", "amount")
  if summary_at < 0 or header_at < 0 or header_at <= summary_at + 1:
    raise _Refusal("KUSTOM_SETTLEMENT_NOT_RECOGNIZED")
  summary = _CsvRecord(_column_index(records[summary_at]), records[summary_at + 1])
  header = records[header_at]
  merchant_id = summary.cell("merchant_id")
  if not merchant_id or "capture_date" not in header:
    raise _Refusal("KUSTOM_SETTLEMENT_NOT_RECOGNIZED")
  if "tax_rate_1" not in header or "tax_amount_1" not in header:
    raise _Refusal("KUSTOM_SETTLEMENT_NO_CONSUMER_VAT")
  # Every record of an export is as wide as its header, so a last record that is narrower was cut between two fields: its amount can
  # still add up while a later column (the shipping country) is gone.
  if len(records) - 1 > header_at and len(records[-1]) < len(header):
    raise _Refusal("KUSTOM_SETTLEMENT_CUT_SHORT")
  in_store_columns = [name.startswith("ipp_") for name in header]

  index = _column_index(header)
  transactions = [_CsvRecord(index, fields) for fields in records[header_at + 1 :]]

  # One decimal mark for the whole file, proven by its cells: the portal's minor-units format ("95840") proves none and is refused
  # rather than read as kronor.
  decimal_mark = infer_decimal_mark(
    [
      *(summary.cell(name) for name in _SUMMARY_COLUMNS),
      *(t.cell(name) for t in transactions for name in ("amount", *_VAT_AMOUNT_COLUMNS)),
    ]
  )
  if decimal_mark is None:
    raise _Refusal("KUSTOM_SETTLEMENT_AMOUNT_FORMAT")

  def amount_of(value: str) -> Decimal:
    if value == "":
      return Decimal(0)
    parsed = parse_swedish_amount(value, decimal_mark)
    if parsed is None:
      raise _Refusal("KUSTOM_SETTLEMENT_AMOUNT_FORMAT")
    return abs(parsed)

  totals = {name: amount_of(summary.cell(name)) for name in _SUMMARY_COLUMNS}
  # A payout can be negative (Kustom then pays nothing and books a debt), so the settlement keeps its sign; the totals are amounts
  # and never do.
  settlement = parse_swedish_amount(summary.cell("total_settlement_amount"), decimal_mark) or Decimal(0)
  payout_date = summary.cell("payout_date")[:10]
  if payout_date and not is_sane_date_string(payout_date):
    raise _Refusal("KUSTOM_SETTLEMENT_DATE_FORMAT")
  settlement_currency = (summary.cell("settlement_currency") or "SEK").upper()
  reference = summary.cell("payment_reference") or None

  entries: list[KustomEntry] = []
  seen: set[str] = set()
  for t in transactions:
    kind = _KINDS.get(t.cell("type").upper())
    if kind is None:
      continue
    if len(entries) == KUSTOM_SETTLEMENT_MAX_ROWS:
      raise _Refusal("KUSTOM_SETTLEMENT_TOO_MANY_ROWS")
    amount = amount_of(t.cell("amount"))
    captured_on = _swedish_day_of(t.cell("capture_date"))
    if captured_on is None:
      raise _Refusal("KUSTOM_SETTLEMENT_DATE_FORMAT")
    row_id = t.cell("capture_id" if kind == "sale" else "refund_id")
    if not row_id:
      raise _Refusal("KUSTOM_SETTLEMENT_ID_COLUMNS_MISSING")
    external_id = (kustom_capture_external_id if kind == "sale" else kustom_refund_external_id)(merchant_id, row_id)
    if external_id in seen:
      raise _Refusal("KUSTOM_SETTLEMENT_DUPLICATE_ROW")
    seen.add(external_id)

    pairs: list[tuple[float, Decimal]] = []
    for i, column in enumerate(_VAT_AMOUNT_COLUMNS, start=1):
      tax = amount_of(t.cell(column))
      if tax != 0:
        basis_points = js_to_number(t.cell(f"tax_rate_{i}"))
        pairs.append((basis_points / 100 if basis_points.is_integer() else math.nan, tax))

    # Where the goods went: the shipping country when the report has it. purchase_country is Kustom's purchase country, or the
    # merchant's when the order had none, so it only ever stands in for Sweden-or-not.
    country = (t.cell("shipping_address_country") or t.cell("purchase_country")).upper() or None
    # Over the row's own fields, so the work stays the size of the file.
    in_store = any(mark and value != "" for mark, value in zip(in_store_columns, t.fields, strict=False))
    hold: KustomHoldReason | None = "in_store" if in_store else "abroad" if country is not None and country != _COUNTRY_SWEDEN else None

    order_id = t.cell("order_id")
    sale_date = t.cell("sale_date")
    # A return is dated when it was registered, not by its original sale.
    order_date = captured_on
    if kind == "sale":
      order_date = _swedish_day_of(sale_date) or (sale_date if is_sane_date_string(sale_date) else captured_on)
    row: WebshopOrderUpsert = {
      "platform": "kustom",
      "store_scope": merchant_id,
      "store_label": f"Kustom {merchant_id}",
      "connection_id": None,
      "row_type": "order" if kind == "sale" else "refund",
      "parent_external_id": None,
      "external_id": external_id,
      "platform_order_id": order_id or row_id,
      "order_number": t.cell("merchant_reference1") or t.cell("short_order_id") or order_id or row_id,
      "status": "",
      "is_paid": False,
      "order_date": order_date,
      "paid_date": captured_on,
      "currency": (t.cell("posting_currency") or settlement_currency).upper(),
      "total": amount if kind == "sale" else -amount,
      "total_tax": Decimal(0),
      "vat_breakdown": [],
      "line_items": [],
      "customer_name": None,
      "customer_company": None,
      "customer_email": None,
      "customer_orgnr": None,
      "customer_country": country,
      "payment_method": "kustom",
      "payment_method_title": None,
      "gateway_reference": reference,
      "refunded_total": Decimal(0),
    }
    entries.append(KustomEntry(kind=kind, amount=amount, vat=_vat_breakdown_of(amount, pairs), hold=hold, row=row))

  for kind, column in (("sale", "total_sale_amount"), ("return", "total_return_amount")):
    if not equal_ore(sum_ore([entry.amount for entry in entries if entry.kind == kind]), totals[column]):
      raise _Refusal("KUSTOM_SETTLEMENT_TOTALS_MISMATCH")

  named = round_ore(
    totals["total_sale_amount"]
    - totals["total_return_amount"]
    - totals["total_reversal_amount"]
    - totals["total_fee_amount"]
    - totals["total_tax_amount"]
    - totals["total_holdback_amount"]
    + totals["total_release_amount"]
  )
  return KustomSettlementFile(
    payout={
      "reference": reference,
      "merchantId": merchant_id,
      "payoutDate": payout_date or None,
      "currency": settlement_currency,
      "sales": totals["total_sale_amount"],
      "returns": totals["total_return_amount"],
      "reversals": totals["total_reversal_amount"],
      "fees": totals["total_fee_amount"],
      "feeVat": totals["total_tax_amount"],
      "holdback": totals["total_holdback_amount"],
      "release": totals["total_release_amount"],
      "other": round_ore(settlement - named),
      "settlement": settlement,
    },
    entries=entries,
  )


_KINDS: dict[str, Literal["sale", "return"]] = {"SALE": "sale", "RETURN": "return"}


def kustom_order_numbers(file: KustomSettlementFile) -> list[str]:
  """The order numbers of a report's rows, to look up on the Orders page."""
  return list(dict.fromkeys(entry.row["order_number"] for entry in file.entries))
