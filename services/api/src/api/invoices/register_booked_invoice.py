"""src/lib/invoices/register-booked-invoice.ts: register a customer invoice that is already in the books (crm#1094).

A company that moves to Fortknox with an SIE file brings its verifikat but not its kundreskontra: SIE carries no open items,
so 1510 holds a balance no invoice in the register explains. This is the end state the provider migrations reach
(link_migrated_registration_vouchers), one invoice at a time, for an agent reading the reskontra from a PDF:

  - the invoice keeps the number printed on it: the löpnummer the customer received (ML 17 kap 24 §) and the one the
    verifikat text refers to;
  - it links the verifikat that booked it (invoices.journal_entry_id) after the corroboration the migration linker requires:
    posted, not already another invoice's verifikat, and a net debit on 151x equal to the total;
  - nothing is written to the journal. Subtotal, VAT and treatment are read from that verifikat, so the row says what the
    books say. A registration has no lines, so a later kreditfaktura reverses it from the header (build_credit_note_lines'
    fallback): the whole subtotal on the one revenue account of its treatment, the VAT on that rate's 26xx account. The
    shapes that reversal cannot return to the momsdeklaration boxes the sale was declared in are refused: VAT at several
    rates; VAT more than 1 kr off its rate of the rest of the sale (an untaxed part); momsfri revenue (ruta 42) or
    zero-rated revenue next to VAT, or momsfri next to zero-rated; goods sold abroad; VAT on the margin (VMB); vilande moms;
    a ROT/RUT share on 1513;
  - a partly paid invoice carries paid_amount = total - remaining, and the part already paid is one invoice_payments row
    dated the reskontra's date (balance_as_of), without a verifikat: the as-of reskontra reads payment rows as
    authoritative, so without it a later payment would reopen that part at every historical date;
  - faktureringsmetoden only. Under kontantmetoden the payment of an open invoice books its revenue and VAT, and every
    payment flow takes the accrual path once journal_entry_id is set, so a link would leave the sale unbooked.

An invoice already in the register under that number, with no verifikat, is the same door's other end (crm#1302): a provider
migration that wrote the row but never linked it leaves an invoice that reads as unbooked while its sale is in the books.
When that row is this invoice (same customer, currency and total; issued, never a draft or a cancelled row) and the verifikat
passes every rule above, the registration links the row instead of inserting one: journal_entry_id from null, nothing else.
Its lines, VAT and payments are the row's own, so the voucher-shape rules that guard a header-only row do not apply; its
kronor must equal what the verifikat books on 151x, the migration linker's rule.

No invoice_items are written, on purpose: the register's coverage reads "linked to a verifikat, no lines" as an invoice
registered from the books, so registrations never move its boundary.

A foreign-currency invoice (#90, crm#1336) registers against a verifikat whose 151x lines carry its currency and its amount in
it, as the engine's own invoice verifikat do. The verifikat is then the record for both: the caller's total must be what 151x
carries in the invoice's currency, and the rate is the one that gives the booked kronor back (rate_giving_back). A verifikat
in kronor only says neither the invoice's own amount nor its rate, and is refused.
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from functools import cache
from typing import Annotated, Any, Literal, TypedDict
from uuid import UUID

from pydantic import ConfigDict
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.bookkeeping.gross_split import stated_vat_fits_rate
from api.bookkeeping.ledger_line_amount import ledger_line_amount_in
from api.bookkeeping.rows import pg_error_code, pg_error_message, pg_row
from api.common.dates import is_past_due, today_iso_stockholm
from api.common.db_error import db_error
from api.common.invariants.zod import SaneIsoDateSchema
from api.common.js_json import js_number
from api.common.shared_types import FOREIGN_CURRENCIES, InvoiceStatus, VatTreatment
from api.common.zod import OMIT, RefineCtx, ZodModel, ZString, js_trim, max_len, min_len, trim, uuid, zod_refine
from api.companies.invoice_number_series import format_series_number, series_number_of
from api.currency.currency_utils import is_ledger_currency
from api.invoices.insert_row import insert_returning, update_returning
from api.invoices.invoice_payment_row import record_invoice_payment_row
from api.invoices.matchable_statuses import NON_ISSUED_INVOICE_STATUSES
from api.invoices.register_booked_invoice_mode import REGISTER_BOOKED_INVOICE_MODE, RegisterBookedInvoiceMode
from api.invoices.register_booked_rules import (
  RegisteredAmountSchema,
  ReskontraCurrencySchema,
  rate_giving_back,
  refine_registration_dates_and_amounts,
  registration_voucher_label,
  voucher_corroboration_warnings,
)
from api.invoices.reminders_enabled import reminders_active_for
from api.invoices.vat_rules import DOMESTIC_REVERSE_CHARGE_NOTICE, EU_REVERSE_CHARGE_NOTICE, EXPORT_SERVICES_NOTICE_SV
from api.money import ORE_TOLERANCE, from_double, round_ore, to_double
from api.reports.service import ACCOUNT_RUTA

type RegisterBookedInvoiceErrorCode = Literal[
  "CUSTOMER_NOT_FOUND",
  "INVOICE_REGISTER_CASH_METHOD",
  "INVOICE_REGISTER_NUMBER_TAKEN",
  "INVOICE_REGISTER_NUMBER_IN_SERIES",
  "INVOICE_REGISTER_VOUCHER_NOT_FOUND",
  "INVOICE_REGISTER_VOUCHER_NOT_POSTED",
  "INVOICE_REGISTER_OPENING_BALANCE",
  "INVOICE_REGISTER_VOUCHER_TAKEN",
  "INVOICE_REGISTER_VOUCHER_NOT_SALE",
  "INVOICE_REGISTER_VOUCHER_UNSUPPORTED",
  "INVOICE_REGISTER_AMOUNT_MISMATCH",
  "INVOICE_REGISTER_FOREIGN_CURRENCY",
]

# BAS 1510-1519 Kundfordringar: the verifikat of a customer invoice debits it.
_AR_ACCOUNT_PREFIX = "151"
# BAS 1513: the Skatteverket share of a ROT/RUT invoice (fakturamodellen).
_ROT_RUT_RECEIVABLE_ACCOUNT = "1513"

type VatRate = Literal[25, 12, 6]

# Utgående moms on a sale, by rate: 261x, 262x, 263x. The x4 accounts (omvänd betalningsskyldighet, ruta 30-32) and x5
# accounts (import, ruta 60-62) hold VAT a buyer self-assesses on a purchase, never a sale's. The x8 accounts hold vilande
# utgående moms, which the kontantmetod year-end books for invoices still unpaid: never an invoice verifikat's own VAT. The
# x6 accounts hold VAT under vinstmarginalbeskattning (2616, 2626, 2636), charged on the margin, not on the price: a
# header-only kreditfaktura would reverse the price as an ordinary sale in ruta 05.
_OUTPUT_VAT_RATE_BY_PREFIX: Mapping[str, VatRate] = {"261": 25, "262": 12, "263": 6}
_PURCHASE_SIDE_VAT_DIGITS = frozenset({"4", "5"})
_VILANDE_VAT_DIGIT = "8"
_MARGIN_SCHEME_VAT_DIGIT = "6"
_TREATMENT_BY_RATE: Mapping[VatRate, VatTreatment] = {25: "standard_25", 12: "reduced_12", 6: "reduced_6"}


@cache
def _exempt_revenue_accounts() -> tuple[str, ...]:
  """The momsfri revenue accounts of ruta 42 (3004, 3100, 3404, 3980, 3994), read from the declaration's own map so the two
  cannot drift. Alone they are a momsfri sale, which reverses onto 3004 or 3100 in the same ruta; next to VAT or zero-rated
  revenue the header holds one treatment for both parts."""
  return tuple(sorted(account for account, mapping in ACCOUNT_RUTA.items() if mapping["box"] == "ruta42"))


@dataclass(frozen=True, slots=True)
class _ZeroRatedSale:
  treatment: VatTreatment
  moms_ruta: str
  notice: str | None


# The zero-rated sale a BAS revenue account books (rutor 39-41), with the moms_ruta and statutory notice a native invoice of
# that treatment carries. Only these reverse onto their own account through the vat_treatment's revenue account. Goods sold
# abroad (3105 export, 3108 unionsintern leverans) reverse on their goods account only with a delivery country the verifikat
# does not give, and trepartshandel (3107) has no treatment at all: those are refused.
_ZERO_RATED_SALES: Mapping[str, _ZeroRatedSale] = {
  "3305": _ZeroRatedSale("export", "40", EXPORT_SERVICES_NOTICE_SV),
  "3308": _ZeroRatedSale("reverse_charge", "39", EU_REVERSE_CHARGE_NOTICE),
  "3231": _ZeroRatedSale("reverse_charge_domestic", "41", DOMESTIC_REVERSE_CHARGE_NOTICE),
  # Omvänd betalningsskyldighet for other than byggtjänster: the byggtjänster notice would misstate the supply, so none.
  "3232": _ZeroRatedSale("reverse_charge_domestic", "41", None),
  "3233": _ZeroRatedSale("reverse_charge_domestic", "41", None),
}
_GOODS_ABROAD_REVENUE = frozenset({"3105", "3107", "3108"})

# journal_entries.source_type of entries that never book a customer invoice.
_NOT_A_SALE_SOURCE_TYPES = frozenset({"year_end", "storno"})

type _Uuid = Annotated[ZString, uuid()]


class _CommonShape(ZodModel):
  model_config = ConfigDict(extra="forbid")

  customer_id: _Uuid
  invoice_number: Annotated[ZString, trim(), min_len(1), max_len(64)]
  invoice_date: SaneIsoDateSchema
  due_date: SaneIsoDateSchema
  journal_entry_id: _Uuid
  # In the invoice's currency, as are remaining_amount and the paid part.
  total: RegisteredAmountSchema
  # The reskontra's own date: what the remaining balance is stated as of.
  balance_as_of: SaneIsoDateSchema = OMIT
  # The invoice's currency per the reskontra; SEK when left out.
  currency: ReskontraCurrencySchema = OMIT


def _refine_dates_and_amounts(value: Any) -> None:
  ctx = RefineCtx()
  refine_registration_dates_and_amounts(
    ctx,
    invoice_date=value.invoice_date,
    due_date=value.due_date,
    total=value.total,
    remaining_amount=value.remaining_amount,
    balance_as_of=value.balance_as_of,
  )
  ctx.done()


class RegisterBookedInvoiceInputSchema(_CommonShape):
  """The tool's arguments: remaining_amount defaults to the total (unpaid)."""

  remaining_amount: RegisteredAmountSchema = OMIT

  @zod_refine
  def _refine(self) -> "RegisterBookedInvoiceInputSchema":
    _refine_dates_and_amounts(self)
    return self


class RegisterBookedInvoiceParamsSchema(_CommonShape):
  """The staged params: the input with remaining_amount resolved, under the create_invoice pending type."""

  mode: RegisterBookedInvoiceMode
  remaining_amount: RegisteredAmountSchema

  @zod_refine
  def _refine(self) -> "RegisterBookedInvoiceParamsSchema":
    _refine_dates_and_amounts(self)
    return self


type RegisterBookedInvoiceInput = RegisterBookedInvoiceParamsSchema


def to_register_booked_invoice_params(given: RegisterBookedInvoiceInputSchema) -> RegisterBookedInvoiceInput:
  """The staged params for a validated input."""
  values = {name: getattr(given, name) for name in given.model_fields_set}
  if values.get("remaining_amount") is None:
    values["remaining_amount"] = given.total
  # Already validated: model_construct keeps the amounts as the Decimals the input parsed to.
  return RegisterBookedInvoiceParamsSchema.model_construct(**values, mode=REGISTER_BOOKED_INVOICE_MODE)


def _amount(value: Any) -> float:
  return to_double(value) if value else 0.0


def _net_credit(line: Mapping[str, Any]) -> Decimal:
  """Net credit of a verifikat line, to the öre."""
  return round_ore(_amount(line.get("credit_amount")) - _amount(line.get("debit_amount")))


def _receivable_lines(lines: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
  return [line for line in lines if line["account_number"].startswith(_AR_ACCOUNT_PREFIX)]


def receivable_net_debit(lines: Sequence[Mapping[str, Any]]) -> Decimal:
  """Net debit on Kundfordringar (151x): what the verifikat says the customer owes."""
  net = Decimal(0)
  for line in _receivable_lines(lines):
    net = round_ore(to_double(net) + _amount(line.get("debit_amount")) - _amount(line.get("credit_amount")))
  return net


def receivable_foreign_currency(lines: Sequence[Mapping[str, Any]]) -> str | None:
  """The first non-SEK currency on a 151x line, or None when the receivable is booked in kronor."""
  for line in _receivable_lines(lines):
    currency = js_trim(line.get("currency") or "").upper()
    if currency and currency != "SEK":
      return currency
  return None


@dataclass(frozen=True, slots=True)
class ReceivableInCurrency:
  amount: Decimal
  # The one rate the lines name; None when they name none or several.
  stated_rate: float | None


def receivable_in_currency(lines: Sequence[Mapping[str, Any]], currency: str) -> ReceivableInCurrency | None:
  """What the verifikat's 151x lines carry in `currency`: the net debit in it and the one rate they name. None when a 151x
  line that moves kronor carries no amount in `currency`: the verifikat does not say what the invoice is in that currency."""
  amount = Decimal(0)
  rates: set[float] = set()
  for line in _receivable_lines(lines):
    if abs(_net_credit(line)) <= ORE_TOLERANCE:
      continue
    signed = ledger_line_amount_in(line, currency)
    if signed is None:
      return None
    amount = round_ore(amount + signed)
    if line.get("exchange_rate") is not None:
      rate = to_double(line["exchange_rate"])
      if math.isfinite(rate) and rate > 0:
        rates.add(rate)
  return ReceivableInCurrency(amount, next(iter(rates)) if len(rates) == 1 else None)


def _output_vat_in_currency(lines: Sequence[Mapping[str, Any]], currency: str) -> Decimal | None:
  """The output VAT the sale's lines carry in `currency`: the 261x-263x lines derive_invoice_vat_from_voucher counts, or
  None when one of them carries no amount in it (the engine stamps the currency on 151x only)."""
  vat = Decimal(0)
  for line in lines:
    account = line["account_number"]
    if account[:3] not in _OUTPUT_VAT_RATE_BY_PREFIX or account[3:4] in _PURCHASE_SIDE_VAT_DIGITS:
      continue
    if abs(_net_credit(line)) <= ORE_TOLERANCE:
      continue
    signed = ledger_line_amount_in(line, currency)
    if signed is None:
      return None
    vat = round_ore(vat - signed)
  return vat


@dataclass(frozen=True, slots=True)
class DerivedInvoiceVat:
  subtotal: Decimal
  vat_amount: Decimal
  vat_rate: Literal[25, 12, 6, 0]
  vat_treatment: VatTreatment
  # The ruta a native invoice of this treatment states (invoices.moms_ruta); None for a momsfri sale.
  moms_ruta: str | None
  # The statutory notice a native invoice of this treatment carries, and its kreditfaktura repeats.
  reverse_charge_text: str | None


# A sale the header-only registration cannot hold (see the module's docstring).
type UnsupportedVoucherShape = Literal[
  "mixed_vat_rates",
  "vat_not_rate_of_subtotal",
  "zero_rated_with_vat",
  "mixed_zero_rated",
  "mixed_exempt",
  "goods_abroad",
  "margin_scheme_vat",
  "vilande_vat",
]


@dataclass(frozen=True, slots=True)
class UnderivableVoucherVat:
  """`{ ok: false, reason }`."""

  reason: Literal["implausible_vat"] | UnsupportedVoucherShape


def derive_invoice_vat_from_voucher(lines: Sequence[Mapping[str, Any]], total: Decimal) -> DerivedInvoiceVat | UnderivableVoucherVat:
  """Subtotal, VAT, rate and treatment of the invoice, from the verifikat that booked it: the net credit on the output VAT
  accounts, and for a sale without output VAT the zero-rated revenue account it books (3308 EU services, 3305 export services,
  323x omvänd betalningsskyldighet), else momsfri. Refused when the VAT is not plausible for a sale of `total` (negative, or
  not below the total) or the sale has a shape the header alone cannot carry into a kreditfaktura: a taxed sale must be all
  taxed at its one rate (the VAT within 1 kr of that rate of the rest), and momsfri revenue (ruta 42) must stand alone."""
  vat_by_rate: dict[VatRate, Decimal] = {}
  zero_rated: dict[VatTreatment, _ZeroRatedSale] = {}
  goods_abroad = False
  exempt_revenue = False
  for line in lines:
    account = line["account_number"]
    net = _net_credit(line)
    if abs(net) <= ORE_TOLERANCE:
      continue
    line_rate = _OUTPUT_VAT_RATE_BY_PREFIX.get(account[:3])
    if line_rate is not None:
      digit = account[3:4]
      if digit == _VILANDE_VAT_DIGIT:
        return UnderivableVoucherVat("vilande_vat")
      if digit == _MARGIN_SCHEME_VAT_DIGIT:
        return UnderivableVoucherVat("margin_scheme_vat")
      if digit not in _PURCHASE_SIDE_VAT_DIGITS:
        vat_by_rate[line_rate] = round_ore(vat_by_rate.get(line_rate, Decimal(0)) + net)
      continue
    goods_abroad = goods_abroad or account in _GOODS_ABROAD_REVENUE
    exempt_revenue = exempt_revenue or account in _exempt_revenue_accounts()
    zero = _ZERO_RATED_SALES.get(account)
    if zero is not None:
      zero_rated[zero.treatment] = zero

  booked = [(rate, amount) for rate, amount in vat_by_rate.items() if abs(amount) > ORE_TOLERANCE]
  vat_amount = round_ore(sum((amount for _, amount in booked), Decimal(0)))
  if vat_amount < 0 or vat_amount >= total:
    return UnderivableVoucherVat("implausible_vat")
  if goods_abroad:
    return UnderivableVoucherVat("goods_abroad")
  if len(booked) > 1:
    return UnderivableVoucherVat("mixed_vat_rates")

  if booked:
    if zero_rated:
      return UnderivableVoucherVat("zero_rated_with_vat")
    if exempt_revenue:
      return UnderivableVoucherVat("mixed_exempt")
    rate = booked[0][0]
    subtotal = round_ore(total - vat_amount)
    # The kreditfaktura reverses the whole subtotal as sold at this rate, so the VAT must be that rate of it. Further off,
    # part of the sale carried no VAT, and the reversal would take it out of ruta 05 although it was never declared there.
    if not stated_vat_fits_rate(to_double(vat_amount), to_double(subtotal), rate / 100):
      return UnderivableVoucherVat("vat_not_rate_of_subtotal")
    return DerivedInvoiceVat(subtotal, vat_amount, rate, _TREATMENT_BY_RATE[rate], "05", None)

  if len(zero_rated) > 1:
    return UnderivableVoucherVat("mixed_zero_rated")
  if zero_rated and exempt_revenue:
    return UnderivableVoucherVat("mixed_exempt")
  sale = next(iter(zero_rated.values()), None)
  if sale is None:
    return DerivedInvoiceVat(total, Decimal(0), 0, "exempt", None, None)
  return DerivedInvoiceVat(total, Decimal(0), 0, sale.treatment, sale.moms_ruta, sale.notice)


def _or_list(items: Sequence[str]) -> str:
  """ "a, b or c"."""
  return f"{', '.join(items[:-1])} or {items[-1]}" if len(items) > 1 else "".join(items)


_UNSUPPORTED_SHAPE_TEXT: Mapping[UnsupportedVoucherShape | Literal["rot_rut"], str] = {
  "mixed_vat_rates": "books output VAT at more than one rate",
  "vat_not_rate_of_subtotal": ("books output VAT that is not its rate of the rest of the sale (more than 1 kr off), as when part of the sale carries no VAT"),
  "zero_rated_with_vat": "books zero-rated revenue (EU, export or omvänd betalningsskyldighet) next to output VAT",
  "mixed_zero_rated": "books revenue under more than one zero-rated treatment",
  "mixed_exempt": f"books momsfri revenue (ruta 42: {_or_list(_exempt_revenue_accounts())}) next to output VAT or zero-rated revenue",
  "goods_abroad": "books goods sold abroad or in trepartshandel (3105, 3107 or 3108)",
  "margin_scheme_vat": "books VAT under vinstmarginalbeskattning (2616, 2626 or 2636), VAT on the margin rather than the price",
  "vilande_vat": "books vilande utgående moms (2618, 2628 or 2638), the kontantmetod year-end's VAT",
  "rot_rut": "books a ROT/RUT share on 1513",
}


class BookedInvoiceWarning(TypedDict):
  code: Literal["REGISTER_VOUCHER_TEXT", "REGISTER_VOUCHER_DATE", "REGISTER_OVERDUE_NOT_REMINDED"]
  message_sv: str
  message_en: str


@dataclass(frozen=True, slots=True)
class PlannedInvoiceVoucher:
  journal_entry_id: str
  label: str
  entry_date: str
  description: str | None


@dataclass(frozen=True, slots=True)
class BookedInvoicePlan:
  customer_name: str
  voucher: PlannedInvoiceVoucher
  # Set when the register already holds this invoice without its verifikat (see the module's docstring): the registration
  # links that row and writes no other column. Every amount and the status below are then the row's.
  links_invoice_id: str | None
  # The invoice's dates: the caller's for a new row, the row's own when linked.
  invoice_date: str
  due_date: str
  # 'sent' or 'partially_paid' for a new row; a linked row keeps its own.
  status: InvoiceStatus
  # The invoice's own currency: total, subtotal, vat_amount and the paid and remaining parts are in it.
  currency: str
  # The rate that gives the booked kronor back; None for SEK.
  exchange_rate: float | None
  # What the verifikat books, in kronor; for SEK the same as the amounts below.
  total_sek: Decimal
  subtotal_sek: Decimal
  vat_amount_sek: Decimal
  total: Decimal
  subtotal: Decimal
  vat_amount: Decimal
  vat_rate: Decimal
  vat_treatment: VatTreatment
  moms_ruta: str | None
  reverse_charge_text: str | None
  paid_amount: Decimal
  remaining_amount: Decimal
  # The reskontra date the part already paid is dated to; None when nothing is paid.
  paid_as_of: str | None
  warnings: list[BookedInvoiceWarning]


@dataclass(frozen=True, slots=True)
class BookedInvoiceRefusal:
  """`message` is English, naming what the registry sentence cannot (which verifikat, which amounts)."""

  code: RegisterBookedInvoiceErrorCode
  message: str
  details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RegisteredBookedInvoice:
  invoice_id: str
  plan: BookedInvoicePlan


async def _read(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  result = await attempt(session, sql, params)
  if result.error is not None:
    raise db_error(result.error)
  return result.rows


async def _read_one(session: AsyncSession, sql: str, **params: Any) -> dict[str, Any] | None:
  rows = await _read(session, sql, **params)
  return pg_row(rows[0]) if rows else None


def _text(*parts: str) -> str:
  return "".join(parts)


def _js(value: Decimal | float) -> str:
  """`${amount}`."""
  return js_number(to_double(value))


def _money(value: Any) -> Decimal:
  return from_double(to_double(value))


async def plan_booked_invoice_registration(
  session: AsyncSession, company_id: UUID | str, given: RegisterBookedInvoiceInput, *, today: str | None = None
) -> BookedInvoicePlan | BookedInvoiceRefusal:
  """Every rule of the registration, read-only. The staging tool runs it for the preview and the commit runs it again, so a
  verifikat reversed, or a number or verifikat claimed, between staging and approval is refused at approval."""
  refuse = BookedInvoiceRefusal
  company = str(company_id)
  number = given.invoice_number

  settings = await _read_one(
    session,
    """SELECT invoice_prefix, next_invoice_number, send_invoice_reminders, accounting_method FROM company_settings
        WHERE company_id = CAST(:c AS uuid)""",
    c=company,
  )
  if settings is not None and settings["accounting_method"] == "cash":
    return refuse(
      "INVOICE_REGISTER_CASH_METHOD",
      _text(
        "The company uses kontantmetoden: an open invoice's revenue and VAT are booked when it is paid, so it cannot be linked to a verifikat. ",
        "Registering open invoices is supported under faktureringsmetoden only, for now.",
      ),
    )
  currency = given.currency if given.currency is not None else "SEK"
  in_kronor = is_ledger_currency(currency)
  if not in_kronor and currency not in FOREIGN_CURRENCIES:
    return refuse(
      "INVOICE_REGISTER_FOREIGN_CURRENCY",
      f"The invoice is in {currency}, which Fortknox does not invoice in (SEK, {', '.join(FOREIGN_CURRENCIES)}). Leave it out of the register.",
      {"currency": currency},
    )

  customer = await _read_one(
    session, "SELECT id, name, email FROM customers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", id=given.customer_id, c=company
  )
  if customer is None:
    return refuse("CUSTOMER_NOT_FOUND", f"Customer not found: no customer with id {given.customer_id} in this company.")

  def number_taken(invoice_id: str) -> BookedInvoiceRefusal:
    return refuse("INVOICE_REGISTER_NUMBER_TAKEN", f"Invoice number {number} is already in the register (invoice_id {invoice_id}).", {"invoice_id": invoice_id})

  taken = await _read_one(
    session,
    """SELECT id, customer_id, invoice_date, due_date, status, document_type, currency, exchange_rate, total, total_sek, subtotal, subtotal_sek,
              vat_amount, vat_amount_sek, vat_rate, vat_treatment, moms_ruta, reverse_charge_text, paid_amount, remaining_amount, journal_entry_id
         FROM invoices WHERE company_id = CAST(:c AS uuid) AND invoice_number = :number LIMIT 1""",
    c=company,
    number=number,
  )
  # The row the registration links instead of inserting one (crm#1302).
  existing: dict[str, Any] | None = None
  if taken is not None:
    # An issued invoice only: a draft has no verifikat (invoices_draft_has_no_verifikat) and a cancelled row is no sale. A
    # null status reads as the column's default, draft.
    status = taken["status"] if taken["status"] is not None else "draft"
    document_type = taken["document_type"] if taken["document_type"] is not None else "invoice"
    if taken["journal_entry_id"] or status in NON_ISSUED_INVOICE_STATUSES or document_type != "invoice":
      return number_taken(taken["id"])
    taken_currency = taken["currency"] if taken["currency"] is not None else "SEK"
    differs = [
      *([f"customer_id {taken['customer_id'] or 'null'}"] if taken["customer_id"] != given.customer_id else []),
      *([f"currency {taken_currency}"] if taken_currency != currency else []),
      *([f"total {_js(taken['total'])}"] if abs(_money(taken["total"]) - given.total) > ORE_TOLERANCE else []),
    ]
    if differs:
      return refuse(
        "INVOICE_REGISTER_NUMBER_TAKEN",
        _text(
          f"Invoice number {number} is already in the register (invoice_id {taken['id']}) without a verifikat, but it is not this invoice: it has ",
          f"{', '.join(differs)}. Registering links that row only when customer, currency and total are the same.",
        ),
        {"invoice_id": taken["id"]},
      )
    existing = {**taken, "status": status}

  # Fortknox issues invoice_prefix + next_invoice_number, padded to three digits, and never skips a number that is taken. So
  # an old number in that series is one löpnummer with Fortknox's spelling of it ("12" and "012"), and one at or past the
  # counter would be issued a second time later. The counter is never moved here: only the user knows where the old series
  # ended, open items alone do not say. A row being linked keeps the number it already holds, so the series is not asked.
  prefix = settings["invoice_prefix"] if settings is not None else None
  in_series = series_number_of(number, prefix) if settings is not None and existing is None else None
  next_number = settings["next_invoice_number"] if settings is not None and settings["next_invoice_number"] is not None else 1
  if in_series is not None:
    if in_series >= next_number:
      return refuse(
        "INVOICE_REGISTER_NUMBER_IN_SERIES",
        _text(
          f"Invoice number {number} is in the series Fortknox issues itself, which stands at {next_number}: a later invoice would get the same ",
          "number. Set next_invoice_number past the old series' last number (or an invoice_prefix for Fortknox's own series) with ",
          "gnubok_update_company_settings, then retry.",
        ),
        {"invoice_number": number, "next_invoice_number": next_number, "invoice_prefix": prefix},
      )
    issued_spelling = format_series_number(prefix or "", in_series)
    if issued_spelling != number:
      issued = await _read_one(
        session,
        "SELECT id FROM invoices WHERE company_id = CAST(:c AS uuid) AND invoice_number = :issued_spelling LIMIT 1",
        c=company,
        issued_spelling=issued_spelling,
      )
      if issued is not None:
        return number_taken(issued["id"])

  voucher = await _read_one(
    session,
    """SELECT id, voucher_series, voucher_number, entry_date, description, status, source_type FROM journal_entries
        WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)""",
    id=given.journal_entry_id,
    c=company,
  )
  if voucher is None:
    return refuse("INVOICE_REGISTER_VOUCHER_NOT_FOUND", f"Journal entry not found: no verifikat with id {given.journal_entry_id} in this company.")
  label = registration_voucher_label(voucher)
  if voucher["status"] != "posted":
    return refuse(
      "INVOICE_REGISTER_VOUCHER_NOT_POSTED",
      f"Verifikat {label} is {voucher['status']}, not posted: an invoice can only be registered against a posted verifikat.",
      {"status": voucher["status"]},
    )
  # SIE carries an invoice from before the first imported year only inside that year's opening balance: one entry with every
  # receivable summed on 1510, whose VAT lines are the year-end balances, not this invoice's.
  if voucher["source_type"] == "opening_balance":
    return refuse(
      "INVOICE_REGISTER_OPENING_BALANCE",
      _text(
        f"Verifikat {label} is an opening balance (ingående balans), not the verifikat that booked invoice {number}. Import the SIE file of the year the ",
        "invoice was booked in (oldest year first), then register the invoice against that year's verifikat.",
      ),
    )
  if voucher["source_type"] in _NOT_A_SALE_SOURCE_TYPES:
    return refuse(
      "INVOICE_REGISTER_VOUCHER_NOT_SALE",
      f"Verifikat {label} is a {'storno' if voucher['source_type'] == 'storno' else 'year-end'} entry, not the verifikat of a customer invoice.",
      {"source_type": voucher["source_type"]},
    )

  holder = await _read_one(
    session,
    "SELECT id, invoice_number FROM invoices WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = CAST(:je AS uuid) LIMIT 1",
    c=company,
    je=given.journal_entry_id,
  )
  if holder is not None:
    named = holder["invoice_number"] if holder["invoice_number"] is not None else holder["id"]
    return refuse(
      "INVOICE_REGISTER_VOUCHER_TAKEN", f"Verifikat {label} already books invoice {named} (invoice_id {holder['id']}).", {"invoice_id": holder["id"]}
    )

  # The entry is known to be this company's; its amounts stay Decimal.
  lines = await _read(
    session,
    """SELECT account_number, debit_amount, credit_amount, currency, amount_in_currency, exchange_rate, line_description FROM journal_entry_lines
        WHERE journal_entry_id = CAST(:je AS uuid) ORDER BY sort_order""",
    je=given.journal_entry_id,
  )
  voucher_currency = receivable_foreign_currency(lines)
  if in_kronor and voucher_currency:
    return refuse(
      "INVOICE_REGISTER_FOREIGN_CURRENCY",
      _text(
        f"Verifikat {label} books the receivable in {voucher_currency}: register it with currency {voucher_currency}, total and remaining_amount in ",
        f"{voucher_currency} as the reskontra lists them.",
      ),
      {"currency": voucher_currency},
    )
  fx = None if in_kronor else receivable_in_currency(lines, currency)
  if not in_kronor and fx is None:
    return refuse(
      "INVOICE_REGISTER_FOREIGN_CURRENCY",
      _text(
        f"Verifikat {label} books the receivable {f'in {voucher_currency}' if voucher_currency else 'in kronor only'}, not in {currency}: it says neither ",
        f"the invoice's {currency} amount nor its rate, so it cannot be registered as a {currency} invoice.",
      ),
      {"currency": currency, "voucher_currency": voucher_currency or "SEK"},
    )
  total = given.total
  booked = receivable_net_debit(lines)
  if booked <= 0:
    return refuse(
      "INVOICE_REGISTER_VOUCHER_NOT_SALE",
      f"Verifikat {label} has no net debit on 151x: it is not the verifikat of a customer invoice (a payment, or a sale booked under kontantmetoden).",
    )
  if fx is None and abs(booked - total) > ORE_TOLERANCE:
    return refuse(
      "INVOICE_REGISTER_AMOUNT_MISMATCH",
      f"Verifikat {label} debits 151x by {_js(booked)} but the invoice total is {_js(total)} SEK.",
      {"booked_sek": to_double(booked), "expected_sek": to_double(total)},
    )
  # The verifikat is the record for the invoice's own amount too: a total the caller read elsewhere is checked against it,
  # never taken over it.
  if fx is not None and abs(fx.amount - total) > ORE_TOLERANCE:
    return refuse(
      "INVOICE_REGISTER_AMOUNT_MISMATCH",
      f"Verifikat {label} debits 151x by {_js(fx.amount)} {currency} ({_js(booked)} SEK) but the invoice total is {_js(total)} {currency}.",
      {"currency": currency, "booked_in_currency": to_double(fx.amount), "expected_in_currency": to_double(total), "booked_sek": to_double(booked)},
    )
  exchange_rate = rate_giving_back(to_double(total), to_double(booked), fx.stated_rate) if fx is not None else None
  if fx is not None and exchange_rate is None:
    return refuse(
      "INVOICE_REGISTER_FOREIGN_CURRENCY",
      f"Verifikat {label} books {_js(booked)} SEK for {_js(total)} {currency}, which gives no exchange rate an invoice can carry.",
      {"currency": currency, "booked_in_currency": to_double(fx.amount), "booked_sek": to_double(booked)},
    )

  planned_voucher = PlannedInvoiceVoucher(voucher["id"], label, voucher["entry_date"], voucher["description"])
  customer_name = customer["name"] if customer["name"] is not None else ""
  warnings: list[BookedInvoiceWarning] = [
    {"code": warning["code"], "message_sv": warning["message_sv"], "message_en": warning["message_en"]}
    for warning in voucher_corroboration_warnings(
      label=label,
      entry_date=voucher["entry_date"],
      invoice_date=existing["invoice_date"] if existing is not None else given.invoice_date,
      texts=[voucher["description"], *(line["line_description"] for line in lines)],
      references=[number],
    )
  ]
  if existing is not None:
    return _link_plan(existing, customer_name, planned_voucher, booked, warnings)

  # The sale in kronor, as the verifikat books it: for SEK the caller's total, which the check above holds to the booked
  # amount.
  total_sek = booked if fx is not None else total

  def unsupported(reason: UnsupportedVoucherShape | Literal["rot_rut"]) -> BookedInvoiceRefusal:
    return refuse(
      "INVOICE_REGISTER_VOUCHER_UNSUPPORTED",
      _text(
        f"Verifikat {label} {_UNSUPPORTED_SHAPE_TEXT[reason]}: such an invoice cannot be registered this way yet. Leave it out of the register and tell ",
        "the user its amount stays a difference between the kundreskontra and 1510.",
      ),
      {"reason": reason},
    )

  # A ROT/RUT invoice's Skatteverket share needs deduction_total, which the payout and reclaim flows key on; the registration
  # does not model it.
  if any(line["account_number"] == _ROT_RUT_RECEIVABLE_ACCOUNT and abs(_net_credit(line)) > ORE_TOLERANCE for line in lines):
    return unsupported("rot_rut")
  implausible_vat = refuse("INVOICE_REGISTER_VOUCHER_NOT_SALE", f"Verifikat {label} books output VAT that does not fit a sale of {_js(total_sek)} SEK.")
  vat = derive_invoice_vat_from_voucher(lines, total_sek)
  if isinstance(vat, UnderivableVoucherVat):
    return implausible_vat if vat.reason == "implausible_vat" else unsupported(vat.reason)
  # The invoice's VAT in its own currency: what the VAT lines carry in it when they carry it, else the booked kronor at the
  # invoice's rate. The kronor VAT (ML 17 kap. 29 §) is the verifikat's either way.
  vat_amount = vat.vat_amount
  if exchange_rate is not None and vat.vat_amount != 0:
    carried = _output_vat_in_currency(lines, currency)
    vat_amount = carried if carried is not None else round_ore(to_double(vat.vat_amount) / exchange_rate)
  if vat_amount < 0 or vat_amount >= total:
    return implausible_vat

  remaining = round_ore(given.remaining_amount)
  status: InvoiceStatus = "partially_paid" if remaining < total - ORE_TOLERANCE else "sent"
  paid_amount = round_ore(total - remaining)
  # The daily reminder ladder follows only invoices sent from here (reminders policy): a registered one has no delivery
  # history, so with reminders on it is still never reminded by itself. Said where a person could expect otherwise: owed,
  # past due, a customer with an e-mail address, and reminders actually on (product-wide and for the company, crm#95).
  if (
    is_past_due(given.due_date, today if today is not None else today_iso_stockholm())
    and customer["email"]
    and reminders_active_for(settings["send_invoice_reminders"] if settings is not None else None)
  ):
    warnings.append(
      {
        "code": "REGISTER_OVERDUE_NOT_REMINDED",
        "message_sv": _text(
          "Fakturan har förfallit. En registrerad faktura får inga påminnelser av sig själv, eftersom den inte skickades härifrån: skicka en påminnelse ",
          "från fakturan om kunden ska få en.",
        ),
        "message_en": _text(
          "The invoice is past due. A registered invoice gets no reminders by itself, as it was not sent from here: send a reminder from the invoice if ",
          "the customer should get one.",
        ),
      }
    )

  return BookedInvoicePlan(
    customer_name=customer_name,
    voucher=planned_voucher,
    links_invoice_id=None,
    invoice_date=given.invoice_date,
    due_date=given.due_date,
    status=status,
    currency=currency,
    exchange_rate=exchange_rate,
    total_sek=total_sek,
    subtotal_sek=vat.subtotal,
    vat_amount_sek=vat.vat_amount,
    total=total,
    subtotal=vat.subtotal if exchange_rate is None else round_ore(total - vat_amount),
    vat_amount=vat_amount,
    vat_rate=Decimal(vat.vat_rate),
    vat_treatment=vat.vat_treatment,
    moms_ruta=vat.moms_ruta,
    reverse_charge_text=vat.reverse_charge_text,
    paid_amount=paid_amount,
    remaining_amount=remaining,
    paid_as_of=given.balance_as_of if paid_amount > 0 else None,
    warnings=warnings,
  )


def _link_plan(
  row: Mapping[str, Any], customer_name: str, voucher: PlannedInvoiceVoucher, booked: Decimal, warnings: list[BookedInvoiceWarning]
) -> BookedInvoicePlan | BookedInvoiceRefusal:
  """The plan for linking a row the register already holds: its kronor must be what the verifikat books on 151x (the
  migration linker's rule), and every amount the approver sees is the row's own, since none of it is written."""

  def own(column: str, fallback: Decimal) -> Decimal:
    return _money(row[column]) if row[column] is not None else fallback

  total = _money(row["total"])
  total_sek = round_ore(own("total_sek", total))
  if abs(booked - total_sek) > ORE_TOLERANCE:
    return BookedInvoiceRefusal(
      "INVOICE_REGISTER_AMOUNT_MISMATCH",
      f"Verifikat {voucher.label} debits 151x by {_js(booked)} SEK but invoice_id {row['id']} in the register is {_js(total_sek)} SEK.",
      {"booked_sek": to_double(booked), "expected_sek": to_double(total_sek), "invoice_id": row["id"]},
    )
  subtotal = _money(row["subtotal"])
  vat_amount = _money(row["vat_amount"])
  return BookedInvoicePlan(
    customer_name=customer_name,
    voucher=voucher,
    links_invoice_id=row["id"],
    invoice_date=row["invoice_date"],
    due_date=row["due_date"],
    status=row["status"],
    currency=row["currency"] if row["currency"] is not None else "SEK",
    exchange_rate=to_double(row["exchange_rate"]) if row["exchange_rate"] is not None else None,
    total_sek=total_sek,
    subtotal_sek=own("subtotal_sek", subtotal),
    vat_amount_sek=own("vat_amount_sek", vat_amount),
    total=total,
    subtotal=subtotal,
    vat_amount=vat_amount,
    vat_rate=own("vat_rate", Decimal(0)),
    # The column's default, for a row that never set it.
    vat_treatment=row["vat_treatment"] if row["vat_treatment"] is not None else "standard_25",
    moms_ruta=row["moms_ruta"],
    reverse_charge_text=row["reverse_charge_text"],
    paid_amount=own("paid_amount", Decimal(0)),
    remaining_amount=own("remaining_amount", total),
    paid_as_of=None,
    warnings=warnings,
  )


async def register_booked_invoice(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, given: RegisterBookedInvoiceInput, *, today: str | None = None
) -> RegisteredBookedInvoice | BookedInvoiceRefusal:
  """Register the invoice: the plan's rules once more, then one invoices row and, for a partly paid invoice, the payment row
  that dates its paid part. No journal entry or line is written. The rows are one savepoint: when the payment row cannot be
  written the registration goes with it, so a retry is not refused as a number already in the register."""
  plan = await plan_booked_invoice_registration(session, company_id, given, today=today)
  if isinstance(plan, BookedInvoiceRefusal):
    return plan
  company = str(company_id)
  voucher_taken = BookedInvoiceRefusal("INVOICE_REGISTER_VOUCHER_TAKEN", f"Verifikat {plan.voucher.label} already books another invoice.")

  if plan.links_invoice_id is not None:
    try:
      # From null only: a row linked since the plan read it is left alone.
      async with session.begin_nested():
        linked = await update_returning(
          session,
          "invoices",
          {"journal_entry_id": plan.voucher.journal_entry_id},
          {"id": plan.links_invoice_id, "company_id": company},
          "id",
          where_null=["journal_entry_id"],
        )
    except DBAPIError as e:
      if pg_error_code(e) == "23505":
        return voucher_taken
      raise db_error(e) from e
    if not linked:
      return BookedInvoiceRefusal(
        "INVOICE_REGISTER_NUMBER_TAKEN",
        f"Invoice number {given.invoice_number} got a verifikat since the registration was staged (invoice_id {plan.links_invoice_id}).",
        {"invoice_id": plan.links_invoice_id},
      )
    return RegisteredBookedInvoice(plan.links_invoice_id, plan)

  async with session.begin_nested():
    try:
      async with session.begin_nested():
        inserted = await insert_returning(
          session,
          "invoices",
          {
            "user_id": str(user_id),
            "company_id": company,
            "customer_id": given.customer_id,
            "invoice_number": given.invoice_number,
            "invoice_date": given.invoice_date,
            "due_date": given.due_date,
            "status": plan.status,
            "document_type": "invoice",
            "currency": plan.currency,
            # Null for SEK, the columns' default; else dated the day the verifikat booked that rate.
            "exchange_rate": plan.exchange_rate,
            "exchange_rate_date": None if plan.exchange_rate is None else plan.voucher.entry_date,
            "subtotal": plan.subtotal,
            "subtotal_sek": plan.subtotal_sek,
            "vat_amount": plan.vat_amount,
            "vat_amount_sek": plan.vat_amount_sek,
            "total": plan.total,
            "total_sek": plan.total_sek,
            "vat_rate": plan.vat_rate,
            "vat_treatment": plan.vat_treatment,
            "moms_ruta": plan.moms_ruta,
            "reverse_charge_text": plan.reverse_charge_text,
            "paid_amount": plan.paid_amount,
            "remaining_amount": plan.remaining_amount,
            "journal_entry_id": plan.voucher.journal_entry_id,
          },
        )
    except DBAPIError as e:
      if pg_error_code(e) == "23505":
        if "idx_invoices_journal_entry_id_unique" in pg_error_message(e):
          return voucher_taken
        return BookedInvoiceRefusal("INVOICE_REGISTER_NUMBER_TAKEN", f"Invoice number {given.invoice_number} is already in the register.")
      raise db_error(e) from e
    invoice_id: str = inserted["id"]

    # The part paid before the registration, dated the reskontra's date and tied to no verifikat: the payments are in the
    # books already, wherever the old system booked them.
    if plan.paid_amount > 0 and plan.paid_as_of:
      recorded = await record_invoice_payment_row(
        session,
        {
          "userId": str(user_id),
          "companyId": company,
          "invoice": {"id": invoice_id, "currency": plan.currency, "exchange_rate": plan.exchange_rate, "paid_amount": 0},
          "paymentDate": plan.paid_as_of,
          "newPaidAmount": plan.paid_amount,
          "journalEntryId": None,
          "notes": f"Betalt före registreringen enligt kundreskontran per {plan.paid_as_of}",
          # The old system's kundreskontra says it was paid; no pair was chosen here.
          "linkBasis": {"basis": "import_carried_over"},
        },
      )
      if not recorded["ok"]:
        raise db_error({"message": recorded["error"], "code": recorded.get("code")})
  return RegisteredBookedInvoice(invoice_id, plan)
