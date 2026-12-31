"""The underlag for the OSS declaration (unionsordningen) of a quarter: the sales to consumers in other EU countries by country and
VAT rate, in euro, plus the corrections of earlier quarters, from what is booked on the OSS accounts (port of
src/lib/webshop-orders/oss-underlag.ts).

The ledger decides WHICH verifikat count and WHEN: every verifikat dated in the quarter with a line on an OSS account. Its country
and rate come from one of two places:

- The webshop order it books. The "Vi redovisar OSS" country rule books every EU country on one shared pair (3106/2670), so the
  ledger cannot say which country a krona belongs to; the order row can.
- Its accounts, for a verifikat that books no order (an invoice, a sale booked by hand, an imported voucher), when the company keeps
  one sales account per country and rate and the account names both (api.vat.oss_accounts). The sale is placed by its sales account.
  The VAT follows the sales it is booked with: on the VAT account of a country it goes to that country's sales, and between several
  sales it is shared by what their rates make of them. Only the OSS output VAT account, and an account the country rules name for
  several countries, is shared.

A verifikat with neither gets no row: guessing its country and rate from the totals would put a figure in a declaration. It is
listed with a warning, and the quarter is then never answered as a nil return.

What the law asks (Skatteverket, "Deklarera och betala moms i One Stop Shop"; VAT Directive art. 369h; the Commission's OSS guide,
part 3):
- per country: the consideration without VAT and the VAT, per rate;
- in euro, converted at the ECB rate for the last day of the quarter (the next day of publication when the ECB publishes none);
- the VAT with two decimals, never rounded to whole euro;
- a refund, credit or price reduction in the quarter it is booked, as a correction of the quarter the sale was declared in: country,
  quarter and VAT amount only.
Which ECB rate converts a correction neither source says. This uses the rate of the quarter being corrected, so that a full refund
takes back exactly what was declared.

A verifikat placed by its accounts corrects an earlier quarter when it is the storno or the rättelse of a verifikat dated in that
quarter. A refund booked as a verifikat of its own has no link: it is taken off the quarter it is booked in and listed
(refund_vouchers), so the reader can declare it as a correction when it belongs to an earlier quarter.

Amounts are added and divided as doubles, as the TS did, and leave as Decimal. The answer's shape is Accounted's OssUnderlag
(apps/web/src/lib/webshop-orders/oss-underlag.ts).
"""

import asyncio
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.bookkeeping.entry_lines import fetch_entries_with_account_lines
from api.bookkeeping.gross_split import net_vat
from api.bookkeeping.line_side import js_number_or_zero
from api.bookkeeping.rows import pg_row
from api.common.error_messages import get_error_message
from api.common.js_collation import root_collation_key
from api.common.js_regex import js_re
from api.currency import ecb
from api.currency.currency_utils import sek_of_foreign
from api.currency.ecb import EcbRateLookup
from api.logging import Logger
from api.money import Number, from_double, round_ore_double, to_double
from api.vat.account_vat_box import is_vat_box_account
from api.vat.eu_countries import EU_COUNTRIES, is_other_eu_country
from api.vat.oss_accounts import OSS_ALL_EU_COUNTRIES, OssAccountKind, suggest_oss_account
from api.webshop_orders.country_routing import OSS_VAT_ACCOUNT, SWEDISH_RULE_RATES, is_oss_rule, same_vat_rate
from api.webshop_orders.released_booking import read_released_webshop_bookings


class OssQuarter(NamedTuple):
  year: int
  quarter: int

  @property
  def label(self) -> str:
    return f"Q{self.quarter} {self.year}"


def _month_end(year: int, month: int) -> str:
  """The last day of the month; month 13 is January of the next year."""
  return (date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)).isoformat()


def oss_quarter_bounds(year: int, quarter: int) -> tuple[str, str]:
  """ossQuarterBounds: first and last day of a calendar quarter."""
  return date(year, quarter * 3 - 2, 1).isoformat(), _month_end(year, quarter * 3)


def oss_quarter_of(day: str) -> OssQuarter:
  """ossQuarterOf: the calendar quarter a date falls in."""
  return OssQuarter(int(day[:4]), (int(day[5:7]) + 2) // 3)


def oss_deadline(year: int, quarter: int) -> str:
  """ossDeadline: the last day of the month after the quarter. An EU deadline: it does not move to the next banking day (the
  oss_quarterly deadline)."""
  return _month_end(year, quarter * 3 + 1)


class OssAccountCountry(NamedTuple):
  """The country an OSS account names, and the rate when it is a sales account."""

  country: str
  vat_rate: Number | None


@dataclass(frozen=True, slots=True)
class OssClassifyInput:
  """- revenue_accounts: revenue accounts of OSS sales: VAT code 'oss', or named by an OSS country rule.
  - vat_accounts: the OSS output VAT account and those OSS country rules name.
  - entries: the quarter's verifikat with a line on an OSS account, with just those lines.
  - orders: the webshop_orders rows whose verifikat (booked or marked as booked) is one of `entries`.
  - parent_booking_dates: for each refund's parent order not booked in this quarter, the date of its OSS verifikat, or None.
  - account_countries: the country each OSS account names. Accounts that name none are absent.
  - linked_entry_dates: the date of each verifikat that a storno or rättelse in `entries` points at and that is not in `entries`.
  - quarter_orders: Shopify rows to another EU country paid (or ordered) in the quarter, booked or not, for the warnings.
  - released_entry_ids: the verifikat of `quarter_orders` that a storno released them from: such an order is unbooked unless the
    verifikat still books it in this quarter."""

  quarter: OssQuarter
  revenue_accounts: Collection[str]
  vat_accounts: Collection[str]
  entries: Sequence[Mapping[str, Any]] = ()
  orders: Sequence[Mapping[str, Any]] = ()
  parent_booking_dates: Mapping[str, str | None] = field(default_factory=dict)
  account_countries: Mapping[str, OssAccountCountry] = field(default_factory=dict)
  linked_entry_dates: Mapping[str, str] = field(default_factory=dict)
  quarter_orders: Sequence[Mapping[str, Any]] = ()
  released_entry_ids: Collection[str] = ()


@dataclass(slots=True)
class _Sums:
  """Sums in one currency, before the conversion to euro."""

  net: float = 0.0
  vat: float = 0.0
  net_sek: float = 0.0
  vat_sek: float = 0.0


@dataclass(slots=True)
class OssAggregate:
  """The sums per currency, the order and refund rows behind them, and the verifikat placed by their accounts."""

  by_currency: dict[str, _Sums] = field(default_factory=dict)
  order_ids: set[str] = field(default_factory=set)
  voucher_ids: set[str] = field(default_factory=set)

  def add(self, currency: str, amounts: _Sums) -> None:
    current = self.by_currency.setdefault(currency, _Sums())
    current.net += amounts.net
    current.vat += amounts.vat
    current.net_sek = round_ore_double(current.net_sek + amounts.net_sek)
    current.vat_sek = round_ore_double(current.vat_sek + amounts.vat_sek)


@dataclass(slots=True)
class OssRow(OssAggregate):
  """One country and rate. ledger_*: what the verifikat placed by their accounts book in it, for the rate check, and the sales
  lines behind that."""

  ledger_net_sek: float = 0.0
  ledger_vat_sek: float = 0.0
  ledger_lines: int = 0


@dataclass(frozen=True, slots=True)
class OssClassification:
  """`rows` by (country, rate) and `corrections` by (country, corrected quarter); accounts_without_country: the sales accounts on
  verifikat in `unaccounted` that name no country."""

  rows: dict[tuple[str, float], OssRow]
  corrections: dict[tuple[str, OssQuarter], OssAggregate]
  unaccounted: list[dict[str, Any]]
  refund_vouchers: list[dict[str, Any]]
  accounts_without_country: list[str]
  ledger_vat_sek: Decimal
  warnings: list[dict[str, Any]]


_WARNING_TEXT: dict[str, tuple[str, str]] = {
  "unbooked_orders": (
    ("Ordrar till andra EU-länder som betalades under kvartalet är inte bokförda än och finns inte med i underlaget. Bokför dem på Ordrar " + "först."),
    "Orders to other EU countries paid during the quarter are not booked yet and are not in the report. Book them on Orders first.",
  ),
  "foreign_vat_not_oss": (
    ("Ordrar med utländsk moms är bokförda utan OSS-konton och finns inte med i underlaget. Välj OSS-konton under Konton per land och rätta " + "verifikaten."),
    (
      "Orders with foreign VAT are booked without OSS accounts and are not in the report. Choose OSS accounts under Accounts per country and "
      + "correct the vouchers."
    ),
  ),
  "orders_not_placeable": (
    "Ordrar bokförda på OSS-konton saknar ett annat EU-land eller växelkurs och finns inte med i underlaget.",
    "Orders booked on OSS accounts have no other EU country or exchange rate and are not in the report.",
  ),
  "refund_parent_not_oss": (
    (
      "Återbetalningar vars order inte är bokförd som OSS-försäljning finns inte med i underlaget. Redovisa dem som rättelse för det kvartal "
      + "ordern deklarerades i."
    ),
    ("Refunds whose order is not booked as an OSS sale are not in the report. Declare them as a correction of the quarter the order was " + "declared in."),
  ),
  "vouchers_without_order": (
    (
      "Verifikat på OSS-konton i kvartalet har ingen order bakom sig, och kontona anger inte vilket land och vilken momssats de gäller, så de "
      + "finns inte med i beloppen. Bokför du försäljningen på ett konto per land och momssats anger du landet och satsen på kontot under "
      + "Konton per land, så räknas verifikaten med. Annars lägger du till försäljningen, eller återbetalningen, i deklarationen själv: land, "
      + "momssats och belopp tar du ur ditt eget försäljningsunderlag. Försäljning räknas om till euro med ECB:s kurs för kvartalets sista dag."
    ),
    (
      "Vouchers on OSS accounts in the quarter have no order behind them, and the accounts do not say which country and VAT rate they are "
      + "for, so they are left out of the amounts. If you book the sales on one account per country and VAT rate, set the country and the rate "
      + "on the account under Accounts per country and the vouchers are counted. Otherwise add the sale, or the refund, to the return yourself: "
      + "take the country, VAT rate and amounts from your own sales records. Sales are converted to euro at the ECB rate for the last day of "
      + "the quarter."
    ),
  ),
  "refund_vouchers_netted": (
    (
      "Verifikat som minskar OSS-försäljningen är avräknade från kvartalets försäljning i samma land. Gäller ett av dem en försäljning i ett "
      + "tidigare kvartal ska det i stället redovisas som rättelse av det kvartalet. Ett tidigare kvartals verifikat som rättas med storno "
      + "redovisas redan som rättelse."
    ),
    (
      "Vouchers that reduce the OSS sales are taken off the quarter's sales in the same country. If one of them is for a sale in an earlier "
      + "quarter, declare it as a correction of that quarter instead. A voucher of an earlier quarter corrected by reversal is already declared "
      + "as a correction."
    ),
  ),
  "vat_rate_mismatch": (
    (
      "Momsen stämmer inte med momssatsen på de markerade raderna. Kontrollera verifikaten på landets konton: fel momssats på kontot, fel "
      + "momsbelopp, eller moms bokförd på ett konto som inte är angivet som OSS-momskonto."
    ),
    (
      "The VAT does not match the VAT rate on the marked rows. Check the vouchers on that country's accounts: a wrong VAT rate on the "
      + "account, a wrong VAT amount, or VAT booked on an account that is not set as an OSS VAT account."
    ),
  ),
  "rate_unavailable": (
    "ECB:s eurokurs för sista dagen i kvartalet finns inte än eller kunde inte hämtas, så eurobeloppen saknas. Beloppen i kronor stämmer.",
    (
      "The ECB euro rate for the last day of the quarter is not published yet or could not be fetched, so the euro amounts are missing. The "
      + "krona amounts are right."
    ),
  ),
}


def _warning(code: str, order_numbers: Iterable[str] = ()) -> dict[str, Any]:
  message_sv, message_en = _WARNING_TEXT[code]
  numbers = sorted(set(order_numbers), key=lambda number: number.encode("utf-16-be", "surrogatepass"))
  return {"code": code, "message_sv": message_sv, "message_en": message_en, "order_numbers": numbers}


def _money(value: float) -> Decimal:
  return from_double(round_ore_double(value))


def _movement(line: Mapping[str, Any]) -> float:
  """Credit minus debit."""
  return js_number_or_zero(line["credit_amount"]) - js_number_or_zero(line["debit_amount"])


def _linked_entry_id(order: Mapping[str, Any]) -> str | None:
  """The verifikat an order is booked, or marked as booked, on."""
  linked: str | None = order["journal_entry_id"]
  return linked if linked is not None else order["manually_booked_journal_entry_id"]


def _destination_of(order: Mapping[str, Any]) -> str | None:
  """The other EU country an order went to. Sweden is the identification state: a sale to a Swedish consumer is a domestic sale,
  never an OSS one."""
  country = (order["customer_country"] or "").strip().upper()
  return country if country and is_other_eu_country(country) else None


def _signed_buckets(order: Mapping[str, Any], sek_rate: Number) -> list[tuple[float, _Sums]]:
  """The buckets of an order that carry VAT, by rate and signed: a refund row takes the amounts back. Platforms disagree on the sign
  of a refund's buckets (Shopify stores them positive, Zettle negative), so the row type decides. SEK per bucket the way the
  booking builds its lines (booking_lines: round(|amount| x rate))."""
  sign = -1 if order["row_type"] == "refund" else 1
  buckets = []
  for bucket in order["vat_breakdown"]:
    if not to_double(bucket["rate"]) > 0:
      continue
    net, vat = abs(to_double(bucket["net"])), abs(to_double(bucket["tax"]))
    amounts = _Sums(sign * net, sign * vat, sign * to_double(sek_of_foreign(net, sek_rate)), sign * to_double(sek_of_foreign(vat, sek_rate)))
    buckets.append((round_ore_double(to_double(bucket["rate"])), amounts))
  return buckets


# The ledger is kept in kronor: what a verifikat books is converted from SEK.
_LEDGER_CURRENCY = "SEK"


@dataclass(slots=True)
class _LedgerPlacement:
  """What one verifikat books for one country and rate, by its accounts. `lines`: the sales lines behind the net."""

  country: str
  vat_rate: float
  net_sek: float = 0.0
  vat_sek: float = 0.0
  lines: int = 0


def _share_vat_line(placements: Sequence[_LedgerPlacement], line_sek: float) -> None:
  """A VAT line shared between the sales it is booked with, in proportion to what their rates make of them, to the öre and summing
  to the line exactly. The proportions are not rounded, so a sale of a few öre still carries its part. Sales that sum to nothing
  give no proportion: the last one takes the line, and the rate check marks its row."""
  weights = [abs(placement.net_sek) * placement.vat_rate for placement in placements]
  total = 0.0
  for weight in weights:
    total += weight
  left = line_sek
  for i, placement in enumerate(placements):
    if i == len(placements) - 1:
      share = left
    else:
      share = 0.0 if total == 0 else round_ore_double((line_sek * weights[i]) / total)
    placement.vat_sek = round_ore_double(placement.vat_sek + share)
    left = round_ore_double(left - share)


def _place_by_accounts(input_: OssClassifyInput, entry: Mapping[str, Any]) -> tuple[list[_LedgerPlacement], list[str]]:
  """The country and rate of what a verifikat books, read from its accounts: the placements (none: it stays unplaced) and the sales
  accounts that name no country.

  Every sales line must sit on an account that names a country and a rate; one that does not leaves the whole verifikat unplaced.
  A VAT line on the VAT account of a country goes to that country's sales in the verifikat; on a shared VAT account it goes to all
  of them. A VAT line with no sale to go to (the payment of last quarter's OSS VAT, VAT for a country the verifikat sells nothing
  to) leaves the verifikat unplaced: what it is the ledger does not say."""
  by_key: dict[tuple[str, float], _LedgerPlacement] = {}
  without: dict[str, None] = {}
  vat_lines: list[tuple[str | None, float]] = []
  for line in entry["lines"]:
    account = line["account_number"]
    named = input_.account_countries.get(account)
    if account in input_.vat_accounts:
      vat_lines.append((named.country if named and named.country != OSS_ALL_EU_COUNTRIES else None, _movement(line)))
    elif account in input_.revenue_accounts:
      if named is None or named.vat_rate is None:
        without[account] = None
        continue
      rate = round_ore_double(to_double(named.vat_rate))
      placement = by_key.setdefault((named.country, rate), _LedgerPlacement(named.country, rate))
      placement.net_sek = round_ore_double(placement.net_sek + _movement(line))
      placement.lines += 1
  if without:
    return [], list(without)

  placements = list(by_key.values())
  for country, movement in vat_lines:
    sales = [placement for placement in placements if country is None or placement.country == country]
    if not sales:
      return [], []
    _share_vat_line(sales, movement)
  return placements, []


# Half a krona per sales line. A VAT amount rounded to whole kronor passes; a wrong rate does not, on any sale above some 50 kronor
# (one percentage point of 50 kr is the half krona).
_RATE_CHECK_SEK_PER_LINE = 0.5


def _ledger_rate_mismatch(vat_rate: float, row: OssRow) -> bool:
  """Whether the VAT the placed verifikat book in a row is not the row's rate of their sales. False for a row of orders only."""
  if row.ledger_lines == 0:
    return False
  sign = (row.ledger_net_sek > 0) - (row.ledger_net_sek < 0)
  expected = sign * net_vat(abs(row.ledger_net_sek), vat_rate / 100)
  return abs(row.ledger_vat_sek - expected) > _RATE_CHECK_SEK_PER_LINE * row.ledger_lines


def _by_voucher(voucher: Mapping[str, Any]) -> tuple[Any, ...]:
  return voucher["entry_date"], root_collation_key(voucher["voucher_series"] or ""), voucher["voucher_number"]


def _voucher_of(input_: OssClassifyInput, entry: Mapping[str, Any]) -> dict[str, Any]:
  """A verifikat on an OSS account, with what it books there: credit minus debit on the revenue and on the VAT accounts."""
  net = vat = 0.0
  for line in entry["lines"]:
    if line["account_number"] in input_.vat_accounts:
      vat += _movement(line)
    elif line["account_number"] in input_.revenue_accounts:
      net += _movement(line)
  return {
    "journal_entry_id": entry["id"],
    "voucher_series": entry["voucher_series"],
    "voucher_number": entry["voucher_number"],
    "entry_date": entry["entry_date"],
    "description": entry["description"],
    "net_sek": _money(net),
    "vat_sek": _money(vat),
  }


def _missing_order_warnings(input_: OssClassifyInput, entry_ids: Collection[str], booked: Collection[str]) -> list[dict[str, Any]]:
  """The quarter's orders that are not in the underlag: not booked yet, or booked with foreign VAT outside the OSS accounts."""
  unbooked: list[str] = []
  foreign_not_oss: list[str] = []
  for order in input_.quarter_orders:
    if not _destination_of(order):
      continue
    linked = _linked_entry_id(order)
    vat_rates = [bucket["rate"] for bucket in order["vat_breakdown"] if to_double(bucket["tax"]) != 0]
    # A verifikat reversed in a later quarter still books the order here.
    released = linked in input_.released_entry_ids and order["id"] not in booked
    if not linked or released:
      handled_elsewhere = order["manually_booked_at"] or order["invoice_id"] or order["legacy_transaction_id"]
      if order["is_paid"] and not handled_elsewhere and vat_rates:
        unbooked.append(order["order_number"])
    elif linked not in entry_ids and any(not any(same_vat_rate(swedish, rate) for swedish in SWEDISH_RULE_RATES) for rate in vat_rates):
      foreign_not_oss.append(order["order_number"])
  return [_warning(code, numbers) for code, numbers in (("unbooked_orders", unbooked), ("foreign_vat_not_oss", foreign_not_oss)) if numbers]


def classify_oss_bookings(input_: OssClassifyInput) -> OssClassification:
  """classifyOssBookings: which orders the quarter's OSS verifikat book, and what is left over.

  - A verifikat and its storno in the same quarter cancel: neither counts.
  - An order counts through the verifikat linked to it, or, when that one was reversed in the quarter, through the rättelse that
    replaced it.
  - A verifikat reversed in a LATER quarter still counts here: in this quarter the books held it, and the storno is that later
    quarter's matter.
  - A verifikat that books no order counts through its accounts when they name a country: in this quarter, or as a correction of the
    quarter of the verifikat it is the storno or rättelse of.
  - Every other verifikat on an OSS account books nothing the underlag can place and is listed in `unaccounted` with its amounts,
    under the warning `vouchers_without_order`."""
  start = oss_quarter_bounds(*input_.quarter)[0]
  by_id = {entry["id"]: entry for entry in input_.entries}
  cancelled = {id_ for entry in input_.entries if entry["reverses_id"] in by_id for id_ in (entry["id"], entry["reverses_id"])}
  correction_of = {entry["correction_of_id"]: entry for entry in input_.entries if entry["correction_of_id"]}

  def booking_entry_of(order: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The verifikat that books an order in this quarter, following rättelser of cancelled ones."""
    current = by_id.get(_linked_entry_id(order) or "")
    seen: set[str] = set()
    while current and current["id"] in cancelled and current["id"] not in seen:
      seen.add(current["id"])
      current = correction_of.get(current["id"])
    return current if current and current["id"] not in cancelled else None

  booked = {order["id"]: (order, entry) for order in input_.orders if (entry := booking_entry_of(order))}

  rows: dict[tuple[str, float], OssRow] = {}
  corrections: dict[tuple[str, OssQuarter], OssAggregate] = {}
  not_placeable: list[str] = []
  refunds_without_oss_parent: list[str] = []
  accounted: set[str] = set()

  for order, entry in booked.values():
    accounted.add(entry["id"])
    country = _destination_of(order)
    if not country or not order["exchange_rate"]:
      not_placeable.append(order["order_number"])
      continue

    # A refund of a sale declared in an earlier quarter corrects that quarter; a refund of a sale in this quarter nets into it.
    corrects: OssQuarter | None = None
    if order["row_type"] == "refund" and order["parent_order_id"] not in booked:
      parent_date = input_.parent_booking_dates.get(order["parent_order_id"])
      if not parent_date or parent_date >= start:
        refunds_without_oss_parent.append(order["order_number"])
        continue
      corrects = oss_quarter_of(parent_date)

    for rate, amounts in _signed_buckets(order, order["exchange_rate"]):
      aggregate = corrections.setdefault((country, corrects), OssAggregate()) if corrects else rows.setdefault((country, rate), OssRow())
      aggregate.order_ids.add(order["id"])
      aggregate.add(order["currency"].upper(), amounts)

  # A verifikat no order books is placed by the country its accounts name.
  accounts_without_country: set[str] = set()
  refund_vouchers: list[dict[str, Any]] = []
  for entry in input_.entries:
    if entry["id"] in cancelled or entry["id"] in accounted:
      continue
    placements, without_country = _place_by_accounts(input_, entry)
    accounts_without_country.update(without_country)
    if not placements:
      continue

    # The storno or rättelse of a verifikat dated before the quarter corrects the quarter that verifikat was declared in. One whose
    # original cannot be read stays outside: which quarter it belongs to is unknown.
    corrects = None
    linked_id = entry["reverses_id"] or entry["correction_of_id"]
    if linked_id and linked_id not in by_id:
      linked_date = input_.linked_entry_dates.get(linked_id)
      if not linked_date:
        continue
      if linked_date < start:
        corrects = oss_quarter_of(linked_date)

    accounted.add(entry["id"])
    for placement in placements:
      amounts = _Sums(placement.net_sek, placement.vat_sek, placement.net_sek, placement.vat_sek)
      if corrects:
        correction = corrections.setdefault((placement.country, corrects), OssAggregate())
        correction.voucher_ids.add(entry["id"])
        correction.add(_LEDGER_CURRENCY, amounts)
        continue
      row = rows.setdefault((placement.country, placement.vat_rate), OssRow())
      row.voucher_ids.add(entry["id"])
      row.add(_LEDGER_CURRENCY, amounts)
      row.ledger_net_sek = round_ore_double(row.ledger_net_sek + placement.net_sek)
      row.ledger_vat_sek = round_ore_double(row.ledger_vat_sek + placement.vat_sek)
      row.ledger_lines += placement.lines
    # A refund booked as a verifikat of its own: nothing links it to the sale.
    if not corrects and (voucher := _voucher_of(input_, entry))["net_sek"] < 0:
      refund_vouchers.append(voucher)

  ledger_vat_sek = 0.0
  unaccounted: list[dict[str, Any]] = []
  for entry in input_.entries:
    voucher = _voucher_of(input_, entry)
    ledger_vat_sek += to_double(voucher["vat_sek"])
    if entry["id"] not in cancelled and entry["id"] not in accounted:
      unaccounted.append(voucher)

  warnings = _missing_order_warnings(input_, by_id.keys(), booked.keys())
  if not_placeable:
    warnings.append(_warning("orders_not_placeable", not_placeable))
  if refunds_without_oss_parent:
    warnings.append(_warning("refund_parent_not_oss", refunds_without_oss_parent))
  if unaccounted:
    warnings.append(_warning("vouchers_without_order"))
  if refund_vouchers:
    warnings.append(_warning("refund_vouchers_netted"))

  return OssClassification(
    rows=rows,
    corrections=corrections,
    unaccounted=sorted(unaccounted, key=_by_voucher),
    refund_vouchers=sorted(refund_vouchers, key=_by_voucher),
    accounts_without_country=sorted(accounts_without_country),
    ledger_vat_sek=_money(ledger_vat_sek),
    warnings=warnings,
  )


def oss_rate_needs(classification: OssClassification, quarter: OssQuarter) -> list[tuple[str, str]]:
  """ossRateNeeds: the (currency, day) pairs whose ECB rate the classification needs, by day and currency."""
  needs = {(currency, oss_quarter_bounds(*quarter)[1]) for row in classification.rows.values() for currency in row.by_currency}
  needs |= {(currency, oss_quarter_bounds(*period)[1]) for (_, period), correction in classification.corrections.items() for currency in correction.by_currency}
  return sorted(needs, key=lambda need: (need[1], need[0]))


type OssRates = Mapping[tuple[str, str], EcbRateLookup]


def _rate_of(rates: OssRates, currency: str, day: str) -> ecb.EcbEuroRate | None:
  lookup = rates.get((currency, day))
  return lookup.rate if lookup is not None and lookup.ok else None


def _to_eur(aggregate: OssAggregate, day: str, rates: OssRates) -> tuple[Decimal, Decimal] | tuple[None, None]:
  """Net and VAT in euro; none while a rate is missing."""
  net = vat = 0.0
  for currency, sums in aggregate.by_currency.items():
    found = _rate_of(rates, currency, day)
    if found is None or not found.rate:
      return None, None
    rate = to_double(found.rate)
    net += sums.net / rate
    vat += sums.vat / rate
  return _money(net), _money(vat)


def _total(values: Iterable[Number]) -> Decimal:
  total = 0.0
  for value in values:
    total += to_double(value)
  return _money(total)


def _total_or_none(values: Sequence[Decimal | None]) -> Decimal | None:
  known = [value for value in values if value is not None]
  return _total(known) if len(known) == len(values) else None


def finalize_oss_underlag(quarter: OssQuarter, classification: OssClassification, rates: OssRates, accounts: Sequence[dict[str, Any]] = ()) -> dict[str, Any]:
  """finalizeOssUnderlag: the underlag from a classification and the ECB rates it needs. `accounts` is what the chart says about the
  OSS accounts (oss_accounts_of); the amounts do not depend on it."""
  start, end = oss_quarter_bounds(*quarter)

  rows: list[dict[str, Any]] = []
  for (country, vat_rate), row in sorted(classification.rows.items(), key=lambda item: item[0]):
    net_eur, vat_eur = _to_eur(row, end, rates)
    rows.append(
      {
        "country": country,
        "vat_rate": from_double(vat_rate),
        "net_eur": net_eur,
        "vat_eur": vat_eur,
        "net_sek": _total(sums.net_sek for sums in row.by_currency.values()),
        "vat_sek": _total(sums.vat_sek for sums in row.by_currency.values()),
        "order_count": len(row.order_ids),
        "voucher_count": len(row.voucher_ids),
        "rate_mismatch": _ledger_rate_mismatch(vat_rate, row),
      }
    )

  corrections: list[dict[str, Any]] = []
  for (country, period), correction in sorted(classification.corrections.items(), key=lambda item: (item[0][1], item[0][0])):
    corrections.append(
      {
        "country": country,
        "period": {"year": period.year, "quarter": period.quarter, "label": period.label},
        "vat_eur": _to_eur(correction, oss_quarter_bounds(*period)[1], rates)[1],
        "vat_sek": _total(sums.vat_sek for sums in correction.by_currency.values()),
        "refund_count": len(correction.order_ids),
        "voucher_count": len(correction.voucher_ids),
      }
    )

  rate_list: list[dict[str, Any]] = []
  for currency, day in oss_rate_needs(classification, quarter):
    rate = _rate_of(rates, currency, day)
    rate_list.append(
      {
        "currency": currency,
        "for_date": day,
        "rate": rate.rate if rate else None,
        "rate_date": rate.date if rate else None,
        "unavailable": rate is None,
      }
    )

  warnings = list(classification.warnings)
  if any(row["rate_mismatch"] for row in rows):
    warnings.append(_warning("vat_rate_mismatch"))
  if any(rate["unavailable"] for rate in rate_list):
    warnings.append(_warning("rate_unavailable"))

  # A nil return (nothing to declare; Skatteverket still wants a declaration) only when nothing says otherwise. Empty rows are not
  # enough: a sale booked by hand on the OSS accounts reaches `unaccounted` and the ledger total but never a row, and answering
  # "nothing to declare" beside it invites a nil return for a quarter with OSS VAT in the books (crm#1902). Every classification
  # warning names something left outside the underlag; the ledger total catches what no warning names.
  nil_return = not (rows or corrections or classification.unaccounted or classification.warnings or classification.ledger_vat_sek)

  return {
    "period": {
      "year": quarter.year,
      "quarter": quarter.quarter,
      "start": start,
      "end": end,
      "label": quarter.label,
      "deadline": oss_deadline(*quarter),
    },
    "rows": rows,
    "corrections": corrections,
    "totals": {
      "net_eur": _total_or_none([row["net_eur"] for row in rows]),
      "vat_eur": _total_or_none([row["vat_eur"] for row in rows]),
      "corrections_vat_eur": _total_or_none([correction["vat_eur"] for correction in corrections]),
      "net_sek": _total(row["net_sek"] for row in rows),
      "vat_sek": _total(row["vat_sek"] for row in rows),
      "corrections_vat_sek": _total(correction["vat_sek"] for correction in corrections),
    },
    "rates": rate_list,
    "ledger_vat_sek": classification.ledger_vat_sek,
    "unaccounted": classification.unaccounted,
    "refund_vouchers": classification.refund_vouchers,
    "accounts": list(accounts),
    "warnings": warnings,
    "nil_return": nil_return,
  }


@dataclass(frozen=True, slots=True)
class OssChartAccount:
  """A chart account as the underlag reads it: the country it names, or None, and its rate in percent, or None."""

  account_number: str
  account_name: str
  country: str | None
  vat_rate: Decimal | None


# A name that says the account holds VAT.
_VAT_ACCOUNT_NAME = js_re(r"moms|\bvat\b", "i")


def _oss_account(account: OssChartAccount, kind: OssAccountKind, **own: Any) -> dict[str, Any]:
  return {
    "account_number": account.account_number,
    "account_name": account.account_name,
    "kind": kind,
    "country": account.country,
    "vat_rate": None,
    "suggested_country": None,
    "suggested_vat_rate": None,
    "blocks_vouchers": False,
    **own,
  }


def oss_accounts_of(
  *,
  sales_accounts: Sequence[OssChartAccount],
  vat_accounts: Sequence[OssChartAccount],
  oss_vat_accounts: Collection[str],
  accounts_without_country: Collection[str],
) -> list[dict[str, Any]]:
  """ossAccountsOf: the OSS accounts a reader sets the country on: the ones that name one, the sales accounts a verifikat in
  `unaccounted` waits for and, for a company that places sales by account, the VAT accounts whose name states a country (a VAT
  account that names none is not read as OSS VAT, so the sales booked with it would show no VAT).

  sales_accounts: class 3 accounts with VAT code OSS. vat_accounts: 26xx accounts other than 2650. oss_vat_accounts: VAT accounts
  read as OSS VAT whatever they name."""
  accounts: list[dict[str, Any]] = []
  for account in sales_accounts:
    if account.country is not None and account.vat_rate is not None:
      accounts.append(_oss_account(account, "sales", vat_rate=account.vat_rate))
    elif account.account_number in accounts_without_country:
      suggested = suggest_oss_account(account.account_name)
      accounts.append(
        _oss_account(account, "sales", country=None, suggested_country=suggested["country"], suggested_vat_rate=suggested["vat_rate"], blocks_vouchers=True)
      )

  places_by_account = bool(accounts)
  for account in vat_accounts:
    suggested_country = None
    if account.country is None:
      if not places_by_account or account.account_number in oss_vat_accounts or not _VAT_ACCOUNT_NAME.search(account.account_name):
        continue
      suggested_country = suggest_oss_account(account.account_name)["country"]
      if not suggested_country:
        continue
    accounts.append(_oss_account(account, "vat", suggested_country=suggested_country))
  return sorted(accounts, key=lambda account: account["account_number"])


def rule_vat_account_countries(rule_countries: Mapping[str, Collection[str]]) -> dict[str, str]:
  """ruleVatAccountCountries: the country of each VAT account that the OSS country rules name for one country only: a rule "Germany
  books its VAT on this account" says whose VAT the account holds, also for a verifikat that books no order. An account the rules
  name for several countries, or for the EU catch-all, is shared and absent here."""
  countries = {}
  for account, named in rule_countries.items():
    if len(named) == 1 and is_other_eu_country(country := next(iter(named))):
      countries[account] = country
  return countries


def _read_failed(what: str, error: DBAPIError) -> RuntimeError:
  """The TS's plain Error, without the SQLSTATE: get_error_message then answers the message the TS did."""
  return RuntimeError(f"{what} failed: {db_message(error)}")


async def _read(session: AsyncSession, table: str, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  result = await attempt(session, sql, params)
  if result.error is not None:
    raise _read_failed(f"{table} read", result.error)
  return result.rows


@dataclass(frozen=True, slots=True)
class _OssAccounts:
  revenue: set[str]
  vat: set[str]
  countries: dict[str, OssAccountCountry]
  sales_chart: list[OssChartAccount]
  vat_chart: list[OssChartAccount]


def _chart_account(row: Mapping[str, Any]) -> OssChartAccount:
  rate = row["oss_vat_rate"]
  return OssChartAccount(row["account_number"], row["account_name"] or "", row["oss_country"], None if rate is None else from_double(to_double(rate)))


async def _load_oss_accounts(session: AsyncSession, company_id: str) -> _OssAccounts:
  """The company's OSS accounts and the country each names. Revenue: VAT code OSS, or named by an OSS country rule. VAT: the OSS
  output VAT account, those OSS country rules name, and every 26xx account that names a country. A VAT account takes its country
  from its own row, else from the country rules when they name it for one country; with neither it is shared."""
  chart = await _read(
    session,
    "chart_of_accounts",
    """SELECT account_number, account_name, oss_country, oss_vat_rate, default_vat_treatment = 'oss' AS is_oss FROM chart_of_accounts
        WHERE company_id = CAST(:c AS uuid) AND (default_vat_treatment = 'oss' OR account_number LIKE '26%') ORDER BY account_number""",
    {"c": company_id},
  )
  sales_chart = [_chart_account(row) for row in chart if row["is_oss"]]
  vat_chart = [_chart_account(row) for row in chart if is_vat_box_account(row["account_number"])]

  revenue = {account.account_number for account in sales_chart}
  vat = {OSS_VAT_ACCOUNT}
  countries = {a.account_number: OssAccountCountry(a.country, a.vat_rate) for a in sales_chart if a.country is not None and a.vat_rate is not None}
  for account in vat_chart:
    if account.country is not None:
      vat.add(account.account_number)
      countries[account.account_number] = OssAccountCountry(account.country, None)

  stores = await _read(
    session,
    "webshop_store_settings",
    "SELECT country_account_rules FROM webshop_store_settings WHERE company_id = CAST(:c AS uuid)",
    {"c": company_id},
  )
  rule_countries: dict[str, set[str]] = {}
  for store in stores:
    for rule in store["country_account_rules"] or []:
      if rule["mode"] != "accounts" or not is_oss_rule(rule):
        continue
      revenue.add(rule["revenue_account"])
      if vat_account := rule.get("vat_account"):
        vat.add(vat_account)
        rule_countries.setdefault(vat_account, set()).add(rule["country"].upper())
  for number, country in rule_vat_account_countries(rule_countries).items():
    # What the account itself names wins over what the rules say about it.
    countries.setdefault(number, OssAccountCountry(country, None))
  return _OssAccounts(revenue, vat, countries, sales_chart, vat_chart)


async def _load_entry_dates(session: AsyncSession, company_id: str, entry_ids: Collection[str]) -> dict[str, str]:
  """The date of each of the verifikat, for the ones that exist."""
  if not entry_ids:
    return {}
  rows = await _read(
    session,
    "journal_entries",
    """SELECT id, entry_date FROM journal_entries
        WHERE company_id = CAST(:c AS uuid) AND status IN ('posted', 'reversed') AND id = ANY(CAST(:ids AS uuid[]))""",
    {"c": company_id, "ids": sorted(entry_ids)},
  )
  return {str(row["id"]): row["entry_date"].isoformat() for row in rows}


_ORDER_COLUMNS = """id, row_type, parent_order_id, order_number, customer_country, currency, exchange_rate, vat_breakdown, journal_entry_id,
  manually_booked_journal_entry_id, manually_booked_at, invoice_id, legacy_transaction_id, is_paid"""


async def _read_orders(session: AsyncSession, company_id: str, condition: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  rows = await _read(
    session,
    "webshop_orders",
    f"SELECT {_ORDER_COLUMNS} FROM webshop_orders WHERE company_id = CAST(:c AS uuid) AND {condition} ORDER BY id",
    {"c": company_id, **params},
  )
  return [pg_row(row) for row in rows]


async def _load_linked_orders(session: AsyncSession, company_id: str, entry_ids: Collection[str]) -> list[dict[str, Any]]:
  """The orders linked (booked or marked as booked) to any of the verifikat."""
  if not entry_ids:
    return []
  condition = "(journal_entry_id = ANY(CAST(:ids AS uuid[])) OR manually_booked_journal_entry_id = ANY(CAST(:ids AS uuid[])))"
  return await _read_orders(session, company_id, condition, {"ids": sorted(entry_ids)})


async def _load_quarter_orders(session: AsyncSession, company_id: str, start: str, end: str) -> list[dict[str, Any]]:
  """Shopify rows to another EU country paid in the quarter (ordered, when unpaid), for the warnings."""
  return await _read_orders(
    session,
    company_id,
    "platform = 'shopify' AND customer_country = ANY(:countries) AND coalesce(paid_date, order_date) BETWEEN :start AND :end",
    {
      "countries": [country["code"] for country in EU_COUNTRIES if country["code"] != "SE"],
      "start": date.fromisoformat(start),
      "end": date.fromisoformat(end),
    },
  )


async def _load_parent_booking_dates(session: AsyncSession, company_id: str, parent_ids: Collection[str], accounts: Sequence[str]) -> dict[str, str | None]:
  """For each parent order: the date of its OSS verifikat, or None when it has none (not booked, or booked without an OSS account)."""
  dates: dict[str, str | None] = dict.fromkeys(parent_ids)
  if not dates:
    return dates
  rows = await _read(
    session,
    "webshop_orders",
    """SELECT o.id, e.entry_date FROM webshop_orders o
         JOIN journal_entries e ON e.id = coalesce(o.journal_entry_id, o.manually_booked_journal_entry_id) AND e.company_id = o.company_id
        WHERE o.company_id = CAST(:c AS uuid) AND o.id = ANY(CAST(:ids AS uuid[])) AND e.status IN ('posted', 'reversed')
          AND EXISTS (SELECT 1 FROM journal_entry_lines l WHERE l.journal_entry_id = e.id AND l.account_number = ANY(:accounts))""",
    {"c": company_id, "ids": sorted(dates), "accounts": list(accounts)},
  )
  return dates | {str(row["id"]): row["entry_date"].isoformat() for row in rows}


async def generate_oss_underlag(session: AsyncSession, company_id: UUID | str, year: int, quarter: int) -> dict[str, Any]:
  """generateOssUnderlag: the OSS underlag for a calendar quarter."""
  company = str(company_id)
  ref = OssQuarter(year, quarter)
  start, end = oss_quarter_bounds(year, quarter)
  oss = await _load_oss_accounts(session, company)
  accounts = sorted(oss.revenue | oss.vat)

  try:
    entries = await fetch_entries_with_account_lines(
      session,
      UUID(company),
      start=date.fromisoformat(start),
      end=date.fromisoformat(end),
      accounts=accounts,
      statuses=["posted", "reversed"],
      all_lines=False,
    )
  except DBAPIError as err:
    raise _read_failed("get_entries_with_account_lines", err) from err
  entry_ids = {entry["id"] for entry in entries}
  quarter_orders = await _load_quarter_orders(session, company, start, end)
  orders = await _load_linked_orders(session, company, entry_ids)
  released = await read_released_webshop_bookings(session, company, [order["journal_entry_id"] for order in quarter_orders])
  parent_ids = {order["parent_order_id"] for order in orders if order["row_type"] == "refund" and order["parent_order_id"]}
  parent_booking_dates = await _load_parent_booking_dates(session, company, parent_ids - {order["id"] for order in orders}, accounts)
  # The verifikat a storno or rättelse of the quarter points at, when it is dated outside the quarter: its date names the quarter
  # being corrected.
  linked_ids = {id_ for entry in entries for id_ in (entry["reverses_id"], entry["correction_of_id"]) if id_}

  classification = classify_oss_bookings(
    OssClassifyInput(
      quarter=ref,
      revenue_accounts=oss.revenue,
      vat_accounts=oss.vat,
      entries=entries,
      orders=orders,
      parent_booking_dates=parent_booking_dates,
      account_countries=oss.countries,
      linked_entry_dates=await _load_entry_dates(session, company, linked_ids - entry_ids),
      quarter_orders=quarter_orders,
      released_entry_ids=released.keys(),
    )
  )

  needs = oss_rate_needs(classification, ref)
  lookups = await asyncio.gather(*(ecb.fetch_ecb_euro_rate(currency, day) for currency, day in needs))
  return finalize_oss_underlag(
    ref,
    classification,
    dict(zip(needs, lookups, strict=True)),
    oss_accounts_of(
      sales_accounts=oss.sales_chart,
      vat_accounts=oss.vat_chart,
      oss_vat_accounts=oss.vat,
      accounts_without_country=classification.accounts_without_country,
    ),
  )


async def get_oss_underlag(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: Mapping[str, Any], *, log: Logger) -> dict[str, Any]:
  """getOssUnderlag: the underlag behind every door: the dashboard routes, v1 and MCP. `input_`: year, quarter. Answers
  `{ok: True, data}` or `{ok: False, code: OSS_UNDERLAG_FAILED, details}`. A read: never a dry run."""
  try:
    async with session.begin_nested():
      return {"ok": True, "data": await generate_oss_underlag(session, company_id, input_["year"], input_["quarter"])}
  except Exception as err:
    log.error("OSS underlag failed", error=repr(err), year=input_["year"], quarter=input_["quarter"])  # noqa: TRY400
    return {"ok": False, "code": "OSS_UNDERLAG_FAILED", "details": {"reason": get_error_message(err)}}
