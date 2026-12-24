"""Register a supplier invoice that is already in the books (crm#1094). Port of src/lib/supplier-invoices/register-booked.ts.

A company that moves to Fortknox with an SIE file brings its verifikat but not its leverantörsreskontra: SIE carries no open
items, so 2440 holds a balance no supplier invoice explains. Every other door that creates a supplier invoice posts its own
registration verifikat under faktureringsmetoden, which books the cost and the ingående moms a second time. This is the end
state the provider migrations reach, an invoice in the reskontra linked to the SIE verifikat that booked it, one invoice at
a time, for an agent reading the old reskontra:

  - the invoice keeps the supplier's number, and the ankomstnummer the old system gave it when the agent has one; that
    number must lie below next_arrival_number, where Fortknox's own series starts, so it is never drawn and the series does
    not move. Without one the invoice takes the next number of that series. A supplier that prints the same number on every
    invoice (an autogiro or contract reference, crm#1039) gets the provider migration's rule: the same number on another
    invoice date is another invoice, registered without a number and with the reference as its payment_reference;
  - it links the verifikat that booked it (registration_journal_entry_id) after the corroboration the migration linker
    requires: posted, not already another supplier invoice's verifikat, and a net credit on 244x equal to the total;
  - nothing is written to the journal. The rows are the verifikat's own kontering, every line but the skuld on 244x netted
    per account and dimensions, the ingående moms as a row of its own without moms of its own, and the skuld's dimensions
    are the invoice's default_dimensions. A row that nets to a credit (an öresavrundning downwards, a discount) is a
    negative row. Omvänd betalningsskyldighet and import are rows too, with reverse_charge off so nothing self-assesses them
    a second time, and the header labelled by the supplier's moms alone (exempt when none). A kreditfaktura reverses its
    original from the rows (create_supplier_credit_note_entry), so it returns every account, dimension and momsruta the
    verifikat booked; when the skuld's dimensions cannot be carried that way, the plan says so. The registration itself
    cannot be undone: a kreditfaktura is only for a credit note the supplier actually issued;
  - refused is VAT on 26xx other than ingående moms and the buyer's own VAT (2650, utgående moms on a sale);
  - a partly paid invoice carries paid_amount = total - remaining, and the part already paid is one
    supplier_invoice_payments row dated the reskontra's date (balance_as_of), without a verifikat: the as-of reskontra reads
    payment rows as authoritative, so without it a later payment would reopen that part at every historical date;
  - faktureringsmetoden only. Under kontantmetoden an open invoice's cost and moms are booked when it is paid, and the
    year-end cut-off books every open invoice from its rows, so a registration would book them a second time.

SEK only: a foreign-currency invoice needs its own amount and the rate the old system used, which the verifikat does not give.
"""

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Annotated, Any, Literal, TypedDict
from uuid import UUID

import structlog
from pydantic import ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message, sqlstate
from api.bookkeeping.rows import pg_row
from api.common.db_error import db_error
from api.common.invariants.zod import SaneIsoDateSchema
from api.common.js_json import js_number
from api.common.zod import OMIT, RefineCtx, ZInt, ZodModel, ZString, gt, js_trim, lte, max_len, min_len, trim, uuid, zod_refine
from api.dimensions.resolver import LineDimensions, dimensions_bag_key, normalize_line_dimensions
from api.events.bus import event_bus
from api.events.types import SupplierInvoiceRegistered, event
from api.invoices.register_booked_invoice_mode import REGISTER_BOOKED_INVOICE_MODE, RegisterBookedInvoiceMode
from api.invoices.register_booked_rules import (
  RegisteredAmountSchema,
  ReskontraCurrencySchema,
  refine_registration_dates_and_amounts,
  registration_voucher_label,
  voucher_corroboration_warnings,
)
from api.invoices.supplier_invoice_payment_row import record_supplier_invoice_payment_row
from api.logging import Logger
from api.money import is_zero_ore, round_ore, sum_ore, to_double
from api.reports.service import ACCOUNT_RUTA
from api.supplier_invoices import service as purchasing
from api.supplier_invoices.rows import insert_rows

log: Logger = structlog.get_logger("register-booked-supplier-invoice")

type RegisterBookedSupplierInvoiceErrorCode = Literal[
  "SUPPLIER_NOT_FOUND",
  "SI_REGISTER_CASH_METHOD",
  "SI_REGISTER_FOREIGN_CURRENCY",
  "SI_REGISTER_NUMBER_TAKEN",
  "SI_REGISTER_NUMBER_REUSED",
  "SI_REGISTER_ARRIVAL_NUMBER_TAKEN",
  "SI_REGISTER_ARRIVAL_NUMBER_IN_SERIES",
  "SI_REGISTER_VOUCHER_NOT_FOUND",
  "SI_REGISTER_VOUCHER_NOT_POSTED",
  "SI_REGISTER_OPENING_BALANCE",
  "SI_REGISTER_VOUCHER_TAKEN",
  "SI_REGISTER_VOUCHER_NOT_PURCHASE",
  "SI_REGISTER_AMOUNT_MISMATCH",
  "SI_REGISTER_VOUCHER_UNSUPPORTED",
]

# BAS 2440-2449 Leverantörsskulder: the verifikat of a supplier invoice credits it.
_PAYABLE_ACCOUNT_PREFIX = "244"
# The skuld account every payment and kreditfaktura in Fortknox clears.
_PAYABLE_ACCOUNT = "2440"
# BAS 264x Ingående moms.
_INPUT_VAT_PREFIX = "264"
# BAS 26xx: every VAT account.
_VAT_PREFIX = "26"
# The momsdeklaration rutor of the buyer's own output VAT on a purchase: omvänd betalningsskyldighet (30-32) and import
# (60-62), read from the declaration's own map (ACCOUNT_RUTA) so the two cannot drift.
_SELF_ASSESSED_OUTPUT_RUTOR = frozenset({"ruta30", "ruta31", "ruta32", "ruta60", "ruta61", "ruta62"})
# journal_entries.source_type of entries that never book a supplier invoice.
_NOT_A_PURCHASE_SOURCE_TYPES = frozenset({"year_end", "storno"})
# supplier_invoices.arrival_number is an int4.
_MAX_ARRIVAL_NUMBER = 2147483647

type _Uuid = Annotated[ZString, uuid()]
type _Reference = Annotated[ZString, trim(), min_len(1), max_len(100)]
type _ArrivalNumber = Annotated[ZInt, gt(0), lte(_MAX_ARRIVAL_NUMBER)]


class _CommonShape(ZodModel):
  model_config = ConfigDict(extra="forbid")

  supplier_id: _Uuid
  # The supplier's number as printed on the invoice, kept as is.
  supplier_invoice_number: _Reference
  # The ankomstnummer the old system gave the invoice; omitted, the next one in Fortknox's series.
  arrival_number: _ArrivalNumber = OMIT
  invoice_date: SaneIsoDateSchema
  due_date: SaneIsoDateSchema
  journal_entry_id: _Uuid
  total: RegisteredAmountSchema
  # The reskontra's own date: what the remaining balance is stated as of.
  balance_as_of: SaneIsoDateSchema = OMIT
  # The invoice's currency per the reskontra; anything but SEK is refused.
  currency: ReskontraCurrencySchema = OMIT
  # The OCR number (or other reference) the supplier is paid with.
  payment_reference: _Reference = OMIT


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


class RegisterBookedSupplierInvoiceInputSchema(_CommonShape):
  """The tool's arguments: remaining_amount defaults to the total (unpaid)."""

  remaining_amount: RegisteredAmountSchema = OMIT

  @zod_refine
  def _refine(self) -> "RegisterBookedSupplierInvoiceInputSchema":
    _refine_dates_and_amounts(self)
    return self


class RegisterBookedSupplierInvoiceParamsSchema(_CommonShape):
  """The staged params: the input with remaining_amount resolved, under the create_supplier_invoice_from_inbox pending type."""

  mode: RegisterBookedInvoiceMode
  remaining_amount: RegisteredAmountSchema

  @zod_refine
  def _refine(self) -> "RegisterBookedSupplierInvoiceParamsSchema":
    _refine_dates_and_amounts(self)
    return self


type RegisterBookedSupplierInvoiceInput = RegisterBookedSupplierInvoiceParamsSchema


def to_register_booked_supplier_invoice_params(given: RegisterBookedSupplierInvoiceInputSchema) -> RegisterBookedSupplierInvoiceInput:
  """The staged params for a validated input."""
  values = {name: getattr(given, name) for name in given.model_fields_set}
  if values.get("remaining_amount") is None:
    values["remaining_amount"] = given.total
  # Already validated: model_construct keeps the amounts as the Decimals the input parsed to.
  return RegisterBookedSupplierInvoiceParamsSchema.model_construct(**values, mode=REGISTER_BOOKED_INVOICE_MODE)


def _amount(value: Any) -> float:
  return to_double(value) if value else 0.0


def _net_debit(line: Mapping[str, Any]) -> Decimal:
  """Net debit of a verifikat line, to the öre."""
  return round_ore(_amount(line.get("debit_amount")) - _amount(line.get("credit_amount")))


def _is_payable(account: str) -> bool:
  return account.startswith(_PAYABLE_ACCOUNT_PREFIX)


def _payable_lines(lines: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
  return [line for line in lines if _is_payable(line["account_number"])]


def payable_net_credit(lines: Sequence[Mapping[str, Any]]) -> Decimal:
  """Net credit on Leverantörsskulder (244x): what the verifikat says the company owes the supplier."""
  return sum_ore([-_net_debit(line) for line in _payable_lines(lines)])


def payable_foreign_currency(lines: Sequence[Mapping[str, Any]]) -> str | None:
  """The first non-SEK currency on a 244x line, or None when the skuld is booked in kronor."""
  for line in _payable_lines(lines):
    currency = js_trim(line.get("currency") or "").upper()
    if currency and currency != "SEK":
      return currency
  return None


@dataclass(frozen=True, slots=True)
class BookedSupplierInvoiceRow:
  """One row of a registered invoice: a verifikat account (with its dimensions) other than the skuld, netted."""

  account_number: str
  dimensions: LineDimensions
  # The net debit: below zero for a row that nets to a credit (a discount, the output side of a reverse charge).
  amount: Decimal
  # The first text the verifikat gives the account's lines, or None.
  description: str | None


@dataclass(frozen=True, slots=True)
class SupplierInvoiceRowsFromVoucher:
  """`{ ok: true, rows, subtotal, vatAmount }`."""

  rows: list[BookedSupplierInvoiceRow]
  subtotal: Decimal
  vat_amount: Decimal


@dataclass(frozen=True, slots=True)
class UnsupportedSupplierVoucher:
  """`{ ok: false, reason, account }`: a purchase the registration cannot hold (see the module's docstring)."""

  reason: Literal["other_vat"]
  account: str


def _is_self_assessed_output_vat(account: str) -> bool:
  return account in ACCOUNT_RUTA and ACCOUNT_RUTA[account]["box"] in _SELF_ASSESSED_OUTPUT_RUTOR


def _is_input_vat(account: str) -> bool:
  return account.startswith(_INPUT_VAT_PREFIX)


def supplier_invoice_rows_from_voucher(lines: Sequence[Mapping[str, Any]]) -> SupplierInvoiceRowsFromVoucher | UnsupportedSupplierVoucher:
  """The invoice's rows from the verifikat that booked it: every line but the skuld on 244x, netted per account and
  dimensions, in the verifikat's order, a row that nets to a credit included. Moms is the ingående moms on 264x beyond the
  buyer's own VAT, which the verifikat declares on 26x4/26x5 and deducts on 264x: the supplier charged none of it. It is
  never below zero, since a partly deductible self-assessment deducts less than it declares. Net is the rest of the rows.
  Refused: VAT on a 26xx account other than ingående moms and the buyer's own."""
  groups: dict[tuple[str, str], BookedSupplierInvoiceRow] = {}
  for line in lines:
    account = line["account_number"]
    if _is_payable(account):
      continue
    dimensions = normalize_line_dimensions({"dimensions": line.get("dimensions")})
    key = (account, dimensions_bag_key(dimensions))
    row = groups.get(key) or BookedSupplierInvoiceRow(account, dimensions, Decimal(0), None)
    description = row.description if row.description is not None else js_trim(line.get("line_description") or "") or None
    groups[key] = replace(row, amount=round_ore(row.amount + _net_debit(line)), description=description)
  rows = [row for row in groups.values() if not is_zero_ore(row.amount)]

  for row in rows:
    account = row.account_number
    if account.startswith(_VAT_PREFIX) and not _is_input_vat(account) and not _is_self_assessed_output_vat(account):
      return UnsupportedSupplierVoucher("other_vat", account)

  input_vat = sum_ore([row.amount for row in rows if _is_input_vat(row.account_number)])
  # Declared on the credit side, so its rows net below zero.
  own_vat = -sum_ore([row.amount for row in rows if _is_self_assessed_output_vat(row.account_number)])
  vat_amount = input_vat if own_vat <= 0 or is_zero_ore(own_vat) else max(Decimal(0), round_ore(input_vat - own_vat))
  subtotal = round_ore(sum_ore([row.amount for row in rows]) - vat_amount)
  return SupplierInvoiceRowsFromVoucher(rows, subtotal, vat_amount)


def payable_dimensions(lines: Sequence[Mapping[str, Any]], rows: Sequence[BookedSupplierInvoiceRow]) -> LineDimensions | None:
  """The skuld's dimensions as the invoice's default_dimensions, or None when the invoice cannot carry them. A payment or
  kreditfaktura of a supplier invoice debits 2440 under default_dimensions, and the kreditfaktura merges that bag under
  every row's own, the row's value winning per key. The bag therefore reverses the verifikat cell by cell only when the
  244x lines carry one bag and every row already has each of its keys: a key a row lacks would move that row to a cell the
  verifikat never booked."""
  bags: dict[str, tuple[LineDimensions, Decimal]] = {}
  for line in _payable_lines(lines):
    dimensions = normalize_line_dimensions({"dimensions": line.get("dimensions")})
    key = dimensions_bag_key(dimensions)
    _, net = bags.get(key, (dimensions, Decimal(0)))
    bags[key] = (dimensions, round_ore(net + _net_debit(line)))
  booked = [dimensions for dimensions, net in bags.values() if not is_zero_ore(net)]
  if not booked:
    return {}
  if len(booked) > 1:
    return None
  return booked[0] if all(key in row.dimensions for row in rows for key in booked[0]) else None


_TREATMENT_BY_RATE = ((25, "standard_25"), (12, "reduced_12"), (6, "reduced_6"))


def _treatment_of(subtotal: Decimal, vat_amount: Decimal) -> str:
  """The header's momsbehandling, a label: the rows carry the moms on 264x and the buyer's own VAT, so nothing books from
  it. The rate the moms is of the net (within half a percentage point), standard_25 for moms at no one rate, and exempt when
  the supplier charged none. That includes omvänd betalningsskyldighet and import: the label reverse_charge belongs to
  invoices with reverse_charge on, which Fortknox self-assesses, and the two never disagree (create)."""
  if vat_amount <= 0 or is_zero_ore(vat_amount):
    return "exempt"
  percent = to_double(vat_amount) / to_double(subtotal) * 100 if subtotal > 0 else math.nan
  return next((treatment for rate, treatment in _TREATMENT_BY_RATE if abs(percent - rate) < 0.5), "standard_25")


_UNSUPPORTED_SHAPE_TEXT = {
  "other_vat": "books {account}, VAT other than ingående moms (264x) and the buyer's own VAT on a reverse charge or import",
}


class BookedSupplierInvoiceWarning(TypedDict):
  code: Literal[
    "REGISTER_VOUCHER_TEXT", "REGISTER_VOUCHER_DATE", "REGISTER_NUMBER_AS_PAYMENT_REFERENCE", "REGISTER_PAYABLE_ACCOUNT", "REGISTER_PAYABLE_DIMENSIONS"
  ]
  message_sv: str
  message_en: str


@dataclass(frozen=True, slots=True)
class PlannedVoucher:
  journal_entry_id: str
  label: str
  entry_date: str
  description: str | None


class PlannedVoucherLine(TypedDict):
  account_number: str
  debit_amount: Decimal
  credit_amount: Decimal


@dataclass(frozen=True, slots=True)
class BookedSupplierInvoicePlan:
  supplier_name: str
  # The supplier's number as stored: None when the supplier reuses it, which makes it the payment reference.
  supplier_invoice_number: str | None
  # The payment reference as stored: the agent's, or the reused number.
  payment_reference: str | None
  voucher: PlannedVoucher
  # The ankomstnummer the agent gave, or None: the next one in Fortknox's series is drawn at registration.
  arrival_number: int | None
  status: Literal["registered", "partially_paid"]
  total: Decimal
  subtotal: Decimal
  vat_amount: Decimal
  vat_treatment: str
  # The invoice's rows, each with the text it is stored under.
  rows: list[BookedSupplierInvoiceRow]
  # The skuld's dimensions (payable_dimensions); {} when the invoice cannot carry them.
  default_dimensions: LineDimensions
  # The verifikat's lines as the approver checks them.
  voucher_lines: list[PlannedVoucherLine]
  paid_amount: Decimal
  remaining_amount: Decimal
  # The reskontra date the part already paid is dated to; None when nothing is paid.
  paid_as_of: str | None
  warnings: list[BookedSupplierInvoiceWarning]


@dataclass(frozen=True, slots=True)
class BookedSupplierInvoiceRefusal:
  """`message` is English, naming what the registry sentence cannot (which verifikat, which amounts)."""

  code: RegisterBookedSupplierInvoiceErrorCode
  message: str
  details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RegisteredBookedSupplierInvoice:
  supplier_invoice_id: str
  arrival_number: int
  plan: BookedSupplierInvoicePlan


def _text(*parts: str) -> str:
  return "".join(parts)


async def _read(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  result = await attempt(session, sql, params)
  if result.error is not None:
    raise db_error(result.error)
  return result.rows


async def _read_one(session: AsyncSession, sql: str, **params: Any) -> dict[str, Any] | None:
  rows = await _read(session, sql, **params)
  return pg_row(rows[0]) if rows else None


_LIVE_OF_SUPPLIER = """SELECT id, invoice_date FROM supplier_invoices
  WHERE company_id = CAST(:c AS uuid) AND supplier_id = CAST(:supplier AS uuid) AND status NOT IN ('credited', 'reversed')"""


async def plan_booked_supplier_invoice_registration(
  session: AsyncSession, company_id: UUID | str, given: RegisterBookedSupplierInvoiceInput
) -> BookedSupplierInvoicePlan | BookedSupplierInvoiceRefusal:
  """Every rule of the registration, read-only. The staging tool runs it for the preview and the commit runs it again, so a
  verifikat reversed or claimed between staging and approval is refused at approval. A supplier invoice number taken in
  between by an invoice of another date is not refused: the re-run plan stores this one as a reused number, with the number
  as its payment reference, even when the staged card showed it kept."""
  refuse = BookedSupplierInvoiceRefusal
  company = str(company_id)
  number = given.supplier_invoice_number

  settings = await _read_one(session, "SELECT accounting_method, next_arrival_number FROM company_settings WHERE company_id = CAST(:c AS uuid)", c=company)
  if settings is not None and settings["accounting_method"] == "cash":
    return refuse(
      "SI_REGISTER_CASH_METHOD",
      _text(
        "The company uses kontantmetoden: an open supplier invoice's cost and VAT are booked when it is paid, and the year-end cut-off books open invoices ",
        "from their rows, so it cannot be linked to a verifikat. Registering open supplier invoices is supported under faktureringsmetoden only, for now.",
      ),
    )
  if given.currency and given.currency != "SEK":
    return refuse(
      "SI_REGISTER_FOREIGN_CURRENCY",
      f"The invoice is in {given.currency}: only SEK invoices can be registered this way for now. Leave it out of the register.",
      {"currency": given.currency},
    )

  supplier = await _read_one(
    session, "SELECT id, name, archived_at FROM suppliers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", id=given.supplier_id, c=company
  )
  if supplier is None or supplier["archived_at"]:
    return refuse(
      "SUPPLIER_NOT_FOUND",
      f"Supplier {given.supplier_id} is archived: an archived supplier takes no new invoices. Restore it first."
      if supplier is not None
      else f"Supplier not found: no supplier with id {given.supplier_id} in this company.",
    )

  # Some suppliers print the same number on every invoice (an autogiro or contract reference, crm#1039). The same number on
  # another invoice date is another invoice: it registers without a number, the reference kept as its payment_reference. The
  # same number and date is the same invoice, also against one stored that way. An invoice that carries a payment reference
  # of its own cannot keep both. The number is unique per supplier among the live invoices
  # (idx_supplier_invoices_company_supplier_number).
  number_holder = await _read_one(
    session, f"{_LIVE_OF_SUPPLIER} AND supplier_invoice_number = :number LIMIT 1", c=company, supplier=given.supplier_id, number=number
  )
  stored_as_reference = await _read_one(
    session,
    f"""{_LIVE_OF_SUPPLIER} AND supplier_invoice_number IS NULL AND payment_reference = :number
        AND invoice_date = CAST(CAST(:day AS text) AS date) LIMIT 1""",
    c=company,
    supplier=given.supplier_id,
    number=number,
    day=given.invoice_date,
  )
  same_invoice = number_holder if number_holder is not None and number_holder["invoice_date"] == given.invoice_date else stored_as_reference
  if same_invoice is not None:
    return refuse(
      "SI_REGISTER_NUMBER_TAKEN",
      f"Supplier invoice number {number} of this supplier, dated {given.invoice_date}, is already in the register (supplier_invoice_id {same_invoice['id']}).",
      {"supplier_invoice_id": same_invoice["id"]},
    )
  if number_holder is not None and given.payment_reference and given.payment_reference != number:
    return refuse(
      "SI_REGISTER_NUMBER_REUSED",
      _text(
        f"Supplier invoice number {number} is already on this supplier's invoice of {number_holder['invoice_date']} ",
        f"(supplier_invoice_id {number_holder['id']}), so this one, dated {given.invoice_date}, would keep the number as its payment reference, but it has ",
        f"its own ({given.payment_reference}) and cannot keep both. Leave it out of the register and tell the user its amount stays a difference between the ",
        "leverantörsreskontra and 2440.",
      ),
      {"supplier_invoice_id": number_holder["id"], "invoice_date": number_holder["invoice_date"]},
    )

  # get_next_arrival_number draws the largest number in use plus one, never below next_arrival_number. A number below that
  # setting is never drawn, so an old one kept there neither meets a number Fortknox issues nor moves the series. One at or
  # past it would sit in Fortknox's own series, which would continue after it; only the user knows where the old series
  # ended, so the setting is never moved here.
  if given.arrival_number is not None:
    arrival_holder = await _read_one(
      session,
      "SELECT id FROM supplier_invoices WHERE company_id = CAST(:c AS uuid) AND arrival_number = :arrival LIMIT 1",
      c=company,
      arrival=given.arrival_number,
    )
    if arrival_holder is not None:
      return refuse(
        "SI_REGISTER_ARRIVAL_NUMBER_TAKEN",
        _text(
          f"Ankomstnummer {given.arrival_number} is already taken (supplier_invoice_id {arrival_holder['id']}). Leave arrival_number out to give the invoice ",
          "the next number in Fortknox's series.",
        ),
        {"arrival_number": given.arrival_number, "supplier_invoice_id": arrival_holder["id"]},
      )
    next_number = settings["next_arrival_number"] if settings is not None and settings["next_arrival_number"] is not None else 1
    if given.arrival_number >= next_number:
      return refuse(
        "SI_REGISTER_ARRIVAL_NUMBER_IN_SERIES",
        _text(
          f"Ankomstnummer {given.arrival_number} is not below next_arrival_number ({next_number}), where Fortknox's own series starts: kept there it would ",
          "sit in that series, which would continue after it. Set next_arrival_number past the old series' last number with gnubok_update_company_settings, ",
          "then retry, or leave arrival_number out.",
        ),
        {"arrival_number": given.arrival_number, "next_arrival_number": next_number},
      )

  voucher = await _read_one(
    session,
    """SELECT id, voucher_series, voucher_number, entry_date, description, status, source_type FROM journal_entries
        WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)""",
    id=given.journal_entry_id,
    c=company,
  )
  if voucher is None:
    return refuse("SI_REGISTER_VOUCHER_NOT_FOUND", f"Journal entry not found: no verifikat with id {given.journal_entry_id} in this company.")
  label = registration_voucher_label(voucher)
  if voucher["status"] != "posted":
    return refuse(
      "SI_REGISTER_VOUCHER_NOT_POSTED",
      f"Verifikat {label} is {voucher['status']}, not posted: a supplier invoice can only be registered against a posted verifikat.",
      {"status": voucher["status"]},
    )
  # SIE carries an invoice from before the first imported year only inside that year's opening balance: one entry with every
  # skuld summed on 2440.
  if voucher["source_type"] == "opening_balance":
    return refuse(
      "SI_REGISTER_OPENING_BALANCE",
      _text(
        f"Verifikat {label} is an opening balance (ingående balans), not the verifikat that booked supplier invoice {number}. Import the SIE file of the year ",
        "the invoice was booked in (oldest year first), then register the invoice against that year's verifikat.",
      ),
    )
  if voucher["source_type"] in _NOT_A_PURCHASE_SOURCE_TYPES:
    return refuse(
      "SI_REGISTER_VOUCHER_NOT_PURCHASE",
      f"Verifikat {label} is a {'storno' if voucher['source_type'] == 'storno' else 'year-end'} entry, not the verifikat of a supplier invoice.",
      {"source_type": voucher["source_type"]},
    )

  holder = await _read_one(
    session,
    """SELECT id, supplier_invoice_number, arrival_number FROM supplier_invoices
        WHERE company_id = CAST(:c AS uuid) AND registration_journal_entry_id = CAST(:je AS uuid) LIMIT 1""",
    c=company,
    je=given.journal_entry_id,
  )
  if holder is not None:
    named = holder["supplier_invoice_number"] if holder["supplier_invoice_number"] is not None else f"ankomstnummer {holder['arrival_number']}"
    return refuse(
      "SI_REGISTER_VOUCHER_TAKEN",
      f"Verifikat {label} already books supplier invoice {named} (supplier_invoice_id {holder['id']}).",
      {"supplier_invoice_id": holder["id"]},
    )

  # The entry is known to be this company's; its amounts stay Decimal.
  lines = await _read(
    session,
    """SELECT account_number, debit_amount, credit_amount, currency, line_description, dimensions FROM journal_entry_lines
        WHERE journal_entry_id = CAST(:je AS uuid) ORDER BY sort_order""",
    je=given.journal_entry_id,
  )
  currency = payable_foreign_currency(lines)
  if currency:
    return refuse(
      "SI_REGISTER_FOREIGN_CURRENCY",
      f"Verifikat {label} books the skuld in {currency}: only SEK invoices can be registered this way for now.",
      {"currency": currency},
    )
  booked = payable_net_credit(lines)
  if booked <= 0:
    return refuse(
      "SI_REGISTER_VOUCHER_NOT_PURCHASE",
      _text(
        f"Verifikat {label} has no net credit on 244x: it is not the verifikat of a supplier invoice (a payment, a credit note, or a purchase booked under ",
        "kontantmetoden).",
      ),
    )
  total = round_ore(given.total)
  if booked != total:
    booked_sek, expected_sek = to_double(booked), to_double(total)
    return refuse(
      "SI_REGISTER_AMOUNT_MISMATCH",
      f"Verifikat {label} credits 244x by {js_number(booked_sek)} but the invoice total is {js_number(expected_sek)} SEK.",
      {"booked_sek": booked_sek, "expected_sek": expected_sek},
    )

  shape = supplier_invoice_rows_from_voucher(lines)
  if isinstance(shape, UnsupportedSupplierVoucher):
    return refuse(
      "SI_REGISTER_VOUCHER_UNSUPPORTED",
      _text(
        f"Verifikat {label} {_UNSUPPORTED_SHAPE_TEXT[shape.reason].format(account=shape.account)}: such an invoice cannot be registered this way yet. Leave ",
        "it out of the register and tell the user its amount stays a difference between the leverantörsreskontra and 2440.",
      ),
      {"reason": shape.reason, "account": shape.account},
    )
  # A posted verifikat balances (check_journal_entry_balance), so the rows sum to the skuld checked above: what a
  # kreditfaktura debits 2440 by.

  remaining = round_ore(given.remaining_amount)
  paid_amount = round_ore(total - remaining)

  warnings: list[BookedSupplierInvoiceWarning] = [
    {"code": warning["code"], "message_sv": warning["message_sv"], "message_en": warning["message_en"]}
    for warning in voucher_corroboration_warnings(
      label=label,
      entry_date=voucher["entry_date"],
      invoice_date=given.invoice_date,
      texts=[voucher["description"], *(line["line_description"] for line in lines)],
      references=[number, given.arrival_number],
    )
  ]
  if number_holder is not None:
    warnings.append(
      {
        "code": "REGISTER_NUMBER_AS_PAYMENT_REFERENCE",
        "message_sv": _text(
          f"Leverantören har redan en faktura med nummer {number}, daterad {number_holder['invoice_date']}: ett nummer som leverantören ",
          f"återanvänder, till exempel ett avtals- eller autogironummer. Fakturan registreras därför utan nummer, med {number} som betalningsreferens.",
        ),
        "message_en": _text(
          f"The supplier already has an invoice numbered {number}, dated {number_holder['invoice_date']}: a number the supplier reuses, such as a ",
          f"contract or autogiro reference. The invoice is therefore registered without a number, with {number} as its payment reference.",
        ),
      }
    )
  # Payments and kreditfakturor in Fortknox always clear 2440, and the leverantörsreskontra is reconciled against 2440.
  other_payables = sorted({line["account_number"] for line in _payable_lines(lines) if not is_zero_ore(_net_debit(line))} - {_PAYABLE_ACCOUNT})
  if other_payables:
    accounts = ", ".join(other_payables)
    warnings.append(
      {
        "code": "REGISTER_PAYABLE_ACCOUNT",
        "message_sv": _text(
          f"Verifikation {label} bokför leverantörsskulden på {accounts}, men betalningar och kreditfakturor i Fortknox bokförs mot 2440: saldot ",
          "står kvar tills det förs över till 2440.",
        ),
        "message_en": _text(
          f"Verifikat {label} books the skuld on {accounts}, but payments and kreditfakturor in Fortknox clear 2440: that balance stays until it ",
          "is moved to 2440.",
        ),
      }
    )
  skuld_dimensions = payable_dimensions(lines, shape.rows)
  if skuld_dimensions is None:
    warnings.append(
      {
        "code": "REGISTER_PAYABLE_DIMENSIONS",
        "message_sv": _text(
          f"Verifikation {label} bokför leverantörsskulden på dimensioner som fakturan inte kan föra vidare: betalningar och kreditfakturor i ",
          "Fortknox bokför 2440 utan dem, så saldot på 2440 per dimension står kvar tills det omförs.",
        ),
        "message_en": _text(
          f"Verifikat {label} books the skuld under dimensions the invoice cannot carry: payments and kreditfakturor in Fortknox debit 2440 ",
          "without them, so the 2440 balance per dimension stays until it is moved.",
        ),
      }
    )

  fallback_description = js_trim(voucher["description"] or "") or f"Verifikation {label}"
  return BookedSupplierInvoicePlan(
    supplier_name=supplier["name"] if supplier["name"] is not None else "",
    supplier_invoice_number=None if number_holder is not None else number,
    payment_reference=number if number_holder is not None else given.payment_reference,
    voucher=PlannedVoucher(voucher["id"], label, voucher["entry_date"], voucher["description"]),
    arrival_number=given.arrival_number,
    status="partially_paid" if remaining < total else "registered",
    total=total,
    subtotal=shape.subtotal,
    vat_amount=shape.vat_amount,
    vat_treatment=_treatment_of(shape.subtotal, shape.vat_amount),
    rows=[replace(row, description=row.description if row.description is not None else fallback_description) for row in shape.rows],
    default_dimensions=skuld_dimensions or {},
    voucher_lines=[
      {
        "account_number": line["account_number"],
        "debit_amount": round_ore(_amount(line["debit_amount"])),
        "credit_amount": round_ore(_amount(line["credit_amount"])),
      }
      for line in lines
    ],
    paid_amount=paid_amount,
    remaining_amount=remaining,
    paid_as_of=given.balance_as_of if paid_amount > 0 else None,
    warnings=warnings,
  )


async def register_booked_supplier_invoice(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, given: RegisterBookedSupplierInvoiceInput
) -> RegisteredBookedSupplierInvoice | BookedSupplierInvoiceRefusal:
  """Register the invoice: the plan's rules once more, then one supplier_invoices row with the verifikat's rows and, for a
  partly paid invoice, the payment row that dates its paid part. No journal entry or line is written. The rows are one
  savepoint: when one cannot be written the registration goes with it, so a retry is not refused as a number taken."""
  plan = await plan_booked_supplier_invoice_registration(session, company_id, given)
  if isinstance(plan, BookedSupplierInvoiceRefusal):
    return plan

  company = str(company_id)
  arrival_number = plan.arrival_number
  if arrival_number is None:
    arrival_number = await purchasing.get_next_arrival_number(session, UUID(company))

  async with session.begin_nested():
    inserted = await insert_rows(
      session,
      "supplier_invoices",
      {
        "user_id": str(user_id),
        "company_id": company,
        "supplier_id": given.supplier_id,
        "arrival_number": arrival_number,
        "supplier_invoice_number": plan.supplier_invoice_number,
        "invoice_date": given.invoice_date,
        "due_date": given.due_date,
        # When it arrived is not in the reskontra; the invoice date stands in, as in the provider migration.
        "received_date": given.invoice_date,
        "status": plan.status,
        "currency": "SEK",
        "exchange_rate": None,
        "exchange_rate_date": None,
        "vat_treatment": plan.vat_treatment,
        "reverse_charge": False,
        "payment_reference": plan.payment_reference,
        # The skuld's dimensions: a payment or kreditfaktura debits 2440 in the cell the verifikat credited.
        "default_dimensions": plan.default_dimensions,
        "subtotal": plan.subtotal,
        "subtotal_sek": plan.subtotal,
        "vat_amount": plan.vat_amount,
        "vat_amount_sek": plan.vat_amount,
        "total": plan.total,
        "total_sek": plan.total,
        "paid_amount": plan.paid_amount,
        "remaining_amount": plan.remaining_amount,
        "registration_journal_entry_id": plan.voucher.journal_entry_id,
      },
    )
    if inserted.error is not None:
      # The unique indexes: a number taken between the plan's read and this insert.
      taken = db_message(inserted.error) if sqlstate(inserted.error) == "23505" else ""
      if "idx_supplier_invoices_company_supplier_number" in taken:
        return BookedSupplierInvoiceRefusal(
          "SI_REGISTER_NUMBER_TAKEN", f"Supplier invoice number {given.supplier_invoice_number} of this supplier is already in the register."
        )
      if given.arrival_number is not None and "idx_supplier_invoices_company_arrival_number" in taken:
        return BookedSupplierInvoiceRefusal(
          "SI_REGISTER_ARRIVAL_NUMBER_TAKEN", f"Ankomstnummer {given.arrival_number} is already taken.", {"arrival_number": given.arrival_number}
        )
      raise db_error(inserted.error)
    registered = pg_row(inserted.rows[0])
    supplier_invoice_id: str = registered["id"]

    if plan.rows:
      items = await insert_rows(
        session,
        "supplier_invoice_items",
        [
          {
            "supplier_invoice_id": supplier_invoice_id,
            "sort_order": index,
            "description": row.description,
            "quantity": 1,
            "unit": "st",
            "unit_price": row.amount,
            "line_total": row.amount,
            "account_number": row.account_number,
            # The moms is a row of its own on 264x: no row carries moms of its own.
            "vat_rate": 0,
            "vat_amount": 0,
            "dimensions": row.dimensions,
          }
          for index, row in enumerate(plan.rows)
        ],
        returning="id",
      )
      if items.error is not None:
        raise db_error(items.error)

    # The part paid before the registration, dated the reskontra's date and tied to no verifikat: the payments are in the
    # books already, wherever the old system booked them.
    if plan.paid_amount > 0 and plan.paid_as_of:
      recorded = await record_supplier_invoice_payment_row(
        session,
        {
          "userId": str(user_id),
          "companyId": company,
          "invoice": {"id": supplier_invoice_id, "currency": "SEK", "paid_amount": 0},
          "paymentDate": plan.paid_as_of,
          "newPaidAmount": plan.paid_amount,
          "journalEntryId": None,
          "notes": f"Betalt före registreringen enligt leverantörsreskontran per {plan.paid_as_of}",
          # The old system's leverantörsreskontra says it was paid; no pair was chosen here.
          "linkBasis": {"basis": "import_carried_over"},
        },
      )
      if not recorded["ok"]:
        raise db_error({"message": recorded["error"], "code": recorded.get("code")})

  # An open invoice in the reskontra: the retro-match looks for its payment among the bank rows, and webhook subscribers
  # learn of it.
  try:
    await event_bus.emit(event(SupplierInvoiceRegistered(supplier_invoice=registered, company_id=company, user_id=str(user_id))), session=session)
  except Exception as err:
    log.warning("supplier_invoice.registered event emission failed", supplierInvoiceId=supplier_invoice_id, error=str(err))

  return RegisteredBookedSupplierInvoice(supplier_invoice_id, arrival_number, plan)
