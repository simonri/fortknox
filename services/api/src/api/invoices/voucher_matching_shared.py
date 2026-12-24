"""src/lib/invoices/voucher-matching-shared.ts at f55bc8614 (ported early by invoicing.delta.12): the one voucher-link
matcher behind the customer-side and supplier-side "link an existing verifikat as the payment" flows: tolerances, the
candidate search (collect_settlement_vouchers), the capacity rule, the period-lock flags and the scorer; the SEK-booked
settlement gate is api.invoices.sek_booked_settlement. Only the settlement side (customer: 151x credit, or 19xx debit on
kontantmetoden; supplier: 244x debit, or 19xx credit on kontantmetoden), which payment rows already use a voucher, and the
invoice's own references differ, and each side passes those in.

Both sides run on it: api.invoices.voucher_matching (customer) and api.invoices.supplier_voucher_matching.

The TS computes on the doubles PostgREST handed it (floats here, roundOre as round_ore_double).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Literal, NotRequired, TypedDict

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import EntryLinesQuery, fetch_entry_lines
from api.bookkeeping.ledger_line_amount import document_currency, ledger_line_side_amount_in
from api.bookkeeping.link_basis import ScopeFreeLinkBasis
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.rows import pg_error_message
from api.bookkeeping.sql_posting_business_events import voucher_link_kursdifferens_business_event
from api.common.db_error import DatabaseError
from api.common.format import format_amount
from api.currency.currency_utils import is_ledger_currency
from api.integrations.js_date import js_date_ms
from api.invoices.invoice_matching import CONFIDENCE, amounts_match_exact, amounts_match_fuzzy, customer_name_matches, description_mentions_reference
from api.invoices.sek_booked_settlement import sek_booked_settlement
from api.invoices.voucher_label import VoucherNumber
from api.money import js_math_round, round_ore_double, to_double

# ±90 days from the invoice's due_date as the default search window.
DEFAULT_DATE_WINDOW_DAYS = 90
# Tolerance for floating-point comparisons on monetary amounts (0.5 öre).
AMOUNT_TOLERANCE = 0.005
# Date-proximity bump applied when entry_date is within ±7 days of due_date.
DATE_PROXIMITY_BUMP = 0.05
# SQL-side filter for posted, non-storno, non-opening entries.
EXCLUDED_SOURCE_TYPES = ("opening_balance", "storno")

_DAY_MS = 24 * 3600 * 1000


def number(value: Any) -> float:
  """`Number(value) || 0`."""
  return to_double(value) if value is not None else 0.0


def iso_date(value: Any) -> str:
  return value.isoformat() if isinstance(value, date) else str(value)


def stored_remaining(invoice: Mapping[str, Any]) -> float:
  """What an invoice still owes when a verifikat is linked to it, read the way the link RPCs read it: the stored
  remaining_amount whenever there is one, a legitimate 0 included. Falling through to total - paid_amount on a 0 made a
  paid ROT invoice owe Skatteverket's share and leaked rounding drift past the fully-paid refusal."""
  remaining = invoice.get("remaining_amount")
  if remaining is not None and not isinstance(remaining, str):
    return max(0.0, to_double(remaining))
  return max(0.0, round_ore_double(number(invoice.get("total")) - number(invoice.get("paid_amount"))))


_LINKED_INVOICE_SQL = {
  "customer": "SELECT id::text AS id, customer_id::text AS party_id, currency, total, paid_amount, remaining_amount FROM invoices",
  "supplier": "SELECT id::text AS id, supplier_id::text AS party_id, currency, total, paid_amount, remaining_amount FROM supplier_invoices",
}


async def voucher_link_events(
  session: AsyncSession,
  company_id: Any,
  *,
  side: Literal["customer", "supplier"],
  invoice_id: Any,
  journal_entry_id: Any,
  amount: Any = None,
  link_basis: ScopeFreeLinkBasis | None = None,
) -> list[dict[str, Any]]:
  """The payment event of a voucher link, for the kursdifferens verifikat the RPC posts when a foreign-currency invoice is
  settled by a plain-kronor verifikat at another rate. None for an invoice in the ledger currency (the RPC posts nothing
  of its own), for a link that states its share (the RPC settles a share without that fallback) or when the invoice or
  verifikat is not there (the RPC refuses as before). A read error raises: the port logs it under shadow and stops the
  link under strict."""
  if amount is not None:
    return []
  sql = f"{_LINKED_INVOICE_SQL[side]} WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"
  invoice = (await session.execute(text(sql), {"id": str(invoice_id), "c": str(company_id)})).mappings().one_or_none()
  if invoice is None or is_ledger_currency(invoice["currency"]):
    return []
  entry_date = (
    await session.execute(
      text("SELECT entry_date::text FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
      {"id": str(journal_entry_id), "c": str(company_id)},
    )
  ).scalar_one_or_none()
  if entry_date is None:
    return []
  return [
    voucher_link_kursdifferens_business_event(
      {
        "side": side,
        "invoice_id": invoice["id"],
        "party_id": invoice["party_id"],
        "currency": invoice["currency"],
        "remaining": stored_remaining(invoice),
        "voucher_date": entry_date,
      },
      link_basis_columns(link_basis or "user_confirmed"),
    )
  ]


def candidate_amount_band(remaining_amount: float, invoice_total: float) -> tuple[float, float]:
  """The amount band a bank-side (19xx) candidate search is pre-filtered to: a superset of every single-line case the
  scorers accept (exact remaining, exact total, fuzzy ±1% capped at 500). Both inputs are in the invoice's currency."""
  hi = max(remaining_amount, invoice_total)
  lo = min(remaining_amount, invoice_total)
  pad = min(hi * 0.01, 500) + 0.02
  return max(0, lo - pad), hi + pad


def is_date_within_days(a: Any, b: Any, days: int) -> bool:
  ad = js_date_ms(str(a)) if a is not None else None
  bd = js_date_ms(str(b)) if b is not None else None
  if ad is None or bd is None:
    return False
  return abs(ad - bd) <= days * _DAY_MS


@dataclass(frozen=True, slots=True)
class SettlementSearchSide:
  """Which line of a voucher settles the invoice."""

  account_prefix: str
  """Account prefix of the settlement line: 151, 244 or 19."""
  entry_side: Literal["debit", "credit"]
  """The side of that line that settles the invoice."""
  bank_side: bool
  """The 19xx side. Every receipt or payout moves it, so the unfiltered set is the company's whole bank history in the
  window: a SEK search is banded around the invoice (candidate_amount_band) and a foreign one reads only the lines labelled
  with the invoice's currency. A 151x credit or 244x debit is rare enough to read unbanded."""
  also_accounts: tuple[str, ...] = ()
  """Whole account numbers that settle besides the prefix: 2013 on the customer 19xx side (crm#1580), 2018 and 2893 on the
  supplier 19xx side (crm#1817)."""


@dataclass(slots=True)
class SettlementVoucher:
  """One voucher that carries the settlement side, summed in the invoice's currency."""

  entry: Mapping[str, Any]
  amount: float
  line_currency: str | None
  """Currency of the first readable settlement line; None on the SEK-booked fallback."""
  sek_booked: float | None = None
  """The voucher's kronor on the settlement side, set when it settles through the SEK-booked fallback."""
  beyond_prefix: float | None = None
  """Set when lines on SettlementSearchSide.also_accounts are part of `amount`: how much of it they carry (all of it on the
  SEK-booked fallback)."""


# What a paged entry-lines read raises: fetch_all_rows wraps the driver's error.
LINE_READ_ERRORS = (DBAPIError, DatabaseError)


def line_read_message(error: DBAPIError | DatabaseError) -> str:
  return pg_error_message(error) if isinstance(error, DBAPIError) else str(error)


async def collect_settlement_vouchers(
  session: AsyncSession,
  company_id: Any,
  invoice: Mapping[str, Any],
  remaining_amount: float,
  side: SettlementSearchSide,
  *,
  window_days: int,
  sek_booked_allowed: bool,
  log: Any,
  log_context: Mapping[str, Any],
  voucher: VoucherNumber | None = None,
) -> dict[str, SettlementVoucher]:
  """Every posted voucher inside ±window_days of the due date that carries the invoice's settlement side, summed per
  voucher in the invoice's currency (a samlingsverifikation can carry several settlement lines). A voucher whose settlement
  side the invoice's currency cannot read is kept only through the SEK-booked fallback, valued at the invoice's rate,
  exactly as the link validator and the RPC judge it (`sek_booked_allowed`: False where the link refuses that fallback).

  `voucher` is one a person named by its number in the picker's search. It is read at any date, since a verifikat that
  clears an invoice can be booked long after the due date (crm#1434), and its settlement side is read in full, without the
  19xx amount band.

  Read in full, no row cap: a cap drops vouchers before scoring ever sees them. A failed read answers no vouchers, logged,
  rather than breaking the dialog."""
  due = date.fromisoformat(iso_date(invoice["due_date"])[:10])
  # document_currency and not the raw code: a NULL one would send a domestic invoice down the FX path. The label guard in
  # the scorer still compares the raw code.
  invoice_currency = document_currency(invoice.get("currency"))
  amount_column = "credit_amount" if side.entry_side == "credit" else "debit_amount"

  def filter_entries(q: EntryLinesQuery) -> EntryLinesQuery:
    posted = q.eq("company_id", str(company_id)).eq("status", "posted")
    if voucher is not None:
      by_number = posted.eq("voucher_number", voucher.number)
      return by_number if voucher.series is None else by_number.eq("voucher_series", voucher.series)
    window = timedelta(days=window_days)
    return posted.gte("entry_date", (due - window).isoformat()).lte("entry_date", (due + window).isoformat())

  def filter_lines(q: EntryLinesQuery) -> EntryLinesQuery:
    scoped = q.where(
      "account_number LIKE :settlement_prefix OR account_number = ANY(CAST(:also_accounts AS text[]))",
      settlement_prefix=f"{side.account_prefix}%",
      also_accounts=list(side.also_accounts),
    ).gt(amount_column, 0)
    if not side.bank_side or voucher is not None:
      return scoped
    if invoice_currency != "SEK":
      return scoped.eq("currency", invoice_currency)
    floor, ceil = candidate_amount_band(remaining_amount, number(invoice.get("total")))
    return scoped.gte(amount_column, floor).lte(amount_column, ceil)

  try:
    async with session.begin_nested():
      # amount_in_currency is the ONLY column quoted in a foreign invoice's currency (debit and credit are always SEK).
      lines = await fetch_entry_lines(
        session,
        entry_columns="id, voucher_series, voucher_number, entry_date, description, status, source_type, fiscal_period_id, company_id",
        line_columns="id, journal_entry_id, account_number, debit_amount, credit_amount, currency, amount_in_currency",
        filter_entries=filter_entries,
        filter_lines=filter_lines,
      )
  except LINE_READ_ERRORS as e:
    log.warning("voucher candidate query failed", **log_context, message=line_read_message(e))
    return {}

  pending: dict[str, SettlementVoucher] = {}
  side_lines: dict[str, list[dict[str, Any]]] = {}
  unconvertible: set[str] = set()
  for line in lines:
    entry = line.get("journal_entries")
    if not entry or (entry.get("source_type") or "") in EXCLUDED_SOURCE_TYPES:
      continue
    raw_side = number(line[amount_column])
    if raw_side <= 0:
      continue
    entry_id = str(entry["id"])
    found = pending.setdefault(entry_id, SettlementVoucher(entry=entry, amount=0.0, line_currency=None))
    on_other_account = bool(line["account_number"]) and not line["account_number"].startswith(side.account_prefix)
    if on_other_account and found.beyond_prefix is None:
      found.beyond_prefix = 0.0
    side_lines.setdefault(entry_id, []).append({"currency": line["currency"], "amount_in_currency": line["amount_in_currency"], "sideSek": raw_side})
    amount = ledger_line_side_amount_in(line, invoice_currency, side.entry_side)
    if amount is None:
      unconvertible.add(entry_id)
      continue
    if amount <= 0:
      continue
    if found.amount == 0:
      found.line_currency = line["currency"]
    found.amount += float(amount)
    if on_other_account:
      found.beyond_prefix = (found.beyond_prefix or 0.0) + float(amount)

  by_entry: dict[str, SettlementVoucher] = {}
  for entry_id, found in pending.items():
    if entry_id in unconvertible:
      if not sek_booked_allowed:
        continue
      fallback = sek_booked_settlement(side_lines[entry_id], invoice_currency, invoice.get("exchange_rate"), remaining_amount)
      if not fallback["eligible"]:
        continue
      found.amount = round_ore_double(fallback["sekTotal"] / to_double(invoice["exchange_rate"]))
      found.line_currency = None
      found.sek_booked = fallback["sekTotal"]
      if found.beyond_prefix is not None:
        found.beyond_prefix = found.amount
      by_entry[entry_id] = found
    elif found.amount > 0:
      by_entry[entry_id] = found
  return by_entry


class VoucherPaymentUse(TypedDict):
  """A payment row that already points at a candidate voucher, on either side, keyed by its invoice."""

  invoice_id: str
  amount: Any
  currency: str | None


def voucher_capacity(voucher: SettlementVoucher, rows: Sequence[VoucherPaymentUse], invoice_id: str, invoice_currency: str) -> tuple[float, float] | None:
  """What a candidate voucher can still settle for `invoice_id`, as (left, used), as the link RPCs count it on both sides:
  its settlement side less every payment row that points at it for ANOTHER invoice. None when it is no candidate at all:
  already linked to this invoice, carrying a row in another currency (the used part is unreadable), read through the
  SEK-booked fallback while another invoice has a row on it (that fallback reads the voucher as this invoice's whole
  remainder), or nothing left."""
  if any(r["invoice_id"] == invoice_id for r in rows):
    return None
  if voucher.sek_booked is not None and rows:
    return None
  if uses_another_currency(rows, invoice_currency):
    return None
  used = used_amount(rows)
  left = round_ore_double(voucher.amount - used)
  return (left, used) if left > AMOUNT_TOLERANCE else None


def uses_another_currency(rows: Sequence[Mapping[str, Any]], invoice_currency: str) -> bool:
  return any(("SEK" if r["currency"] is None else r["currency"]) != invoice_currency for r in rows)


def used_amount(rows: Sequence[Mapping[str, Any]]) -> float:
  return round_ore_double(sum((number(r["amount"]) for r in rows), 0.0))


class VoucherShareFields(TypedDict):
  """What a candidate tells the picker about the share a link may state."""

  link_amount: NotRequired[float]
  """Set when the voucher has MORE left than the invoice needs: the share to state as `amount` on the link (the invoice's
  remainder). Such a voucher is refused without a stated share, since it settles other debts too."""
  already_linked: NotRequired[float]
  """Set when payment rows for other invoices already use part of the voucher: the candidate's amount is what is left."""
  whole_remainder: NotRequired[Literal[True]]
  """Set on the SEK-booked fallback: the link settles the invoice's whole remainder and refuses a stated share (the
  kursdifferens would be a guess)."""


def voucher_share_fields(left: float, used: float, remaining_amount: float, *, sek_booked: bool) -> VoucherShareFields:
  if sek_booked:
    return {"whole_remainder": True}
  fields: VoucherShareFields = {}
  if left > remaining_amount + AMOUNT_TOLERANCE:
    fields["link_amount"] = round_ore_double(remaining_amount)
  if used > AMOUNT_TOLERANCE:
    fields["already_linked"] = used
  return fields


async def locked_period_ids(session: AsyncSession, period_ids: Sequence[str], *, log: Any, log_context: Mapping[str, Any]) -> set[str]:
  """The fiscal periods among `period_ids` that are closed (is_closed) or locked (locked_at): fiscal_periods has no status
  column. Linking is allowed in a locked period (no journal entry is mutated), so the flag is advisory, and it fails
  CLOSED: when the state cannot be read every period counts as locked, since an over-cautious badge costs nothing while a
  wrongly absent one tells the user a period is writable."""
  if not period_ids:
    return set()
  try:
    async with session.begin_nested():
      locked = await session.execute(
        text("SELECT id::text FROM fiscal_periods WHERE id = ANY(CAST(:ids AS uuid[])) AND (is_closed IS TRUE OR locked_at IS NOT NULL)"),
        {"ids": list(period_ids)},
      )
      return set(locked.scalars())
  except DBAPIError as e:
    log.warning("fiscal period lock state unavailable, flagging candidates as locked", **log_context, reason=pg_error_message(e))
    return set(period_ids)


@dataclass(frozen=True, slots=True)
class VoucherReference:
  """A reference the invoice can be named by in a voucher text."""

  label: str
  """How the reason names it: 'Fakturanummer', 'Ankomstnummer'."""
  value: Any
  counts_without_amount: bool
  """Whether the reference alone, with an amount that does not settle the invoice, is still a strong hint (0.90). True for
  an invoice number; False for our own ankomstnummer (1, 2, 3, ...), which no bank or source system writes on a payment, so
  it counts only with a settling amount (desk crm#64)."""


@dataclass(frozen=True, slots=True)
class VoucherScoreContext:
  currency: Any
  """The invoice's own currency code, raw: the label guard compares it."""
  remaining_amount: float
  total: float
  due_date: str
  window_days: int
  references: tuple[VoucherReference, ...]
  counterparty_name: str | None
  counterparty_label: Literal["kundnamn", "leverantörsnamn"]
  include_shared: bool
  """Offer a voucher with more left than the invoice needs although nothing else ties it to the invoice: a payment of
  several debts, linkable with a stated share. Only person-facing surfaces set it."""

  @property
  def currency_text(self) -> str:
    """The currency as the TS's reason texts print it: a NULL one as `null`."""
    return "null" if self.currency is None else str(self.currency)


type VoucherScore = tuple[float, str]
"""(confidence, match_reason)."""

# Confidence of a voucher offered only because it has more left than the invoice needs (a payment of several debts). The
# amount says nothing about WHICH debts, so it ranks under every amount match and far under the unattended auto-link bar;
# the counterparty's name in the voucher text lifts it one step. Within the class the date is the only thing that tells the
# vouchers apart, so the closer to the due date, the higher: up to the span at the due date, nothing at the window's edge.
# The ceiling, with the name and the 7-day bump, is 0.64: still under "likely match" (0.7).
_SHARED_VOUCHER_CONFIDENCE = 0.4
_SHARED_VOUCHER_COUNTERPARTY_CONFIDENCE = 0.5
_SHARED_VOUCHER_PROXIMITY_SPAN = 0.09


def _due_date_closeness(entry_date: str, due_date: str, window_days: int) -> float:
  """1 at the due date, 0 at the edge of the window or when a date is unreadable."""
  entry_ms, due_ms = js_date_ms(entry_date), js_date_ms(due_date)
  if entry_ms is None or due_ms is None or window_days <= 0:
    return 0.0
  return max(0.0, 1 - abs(entry_ms - due_ms) / _DAY_MS / window_days)


def score_voucher_candidate(
  entry: Mapping[str, Any], amount: float, line_currency: str | None, ctx: VoucherScoreContext, *, shareable: bool = True
) -> VoucherScore | None:
  """Score one voucher against the invoice, or None when it is no candidate.

  A reference in the voucher text (description_mentions_reference: a whole number, never "14" inside "(1814)") earns 0.99
  only with an amount that settles the invoice (its remainder or its total); an invoice number with another amount stays a
  0.90 hint for a person. Then the amount ladder: exact remainder, exact total, fuzzy remainder (±1 % capped at 500), each
  lifted by the counterparty's name, plus a bump within 7 days of the due date.

  `shareable` is False where the voucher cannot take a share (the SEK-booked fallback: the kursdifferens would be a guess)."""
  description = entry.get("description")
  settles_invoice = amounts_match_exact(amount, ctx.remaining_amount) or amounts_match_exact(amount, ctx.total)
  hits = [ref for ref in ctx.references if description_mentions_reference(description, ref.value)]
  if settles_invoice and hits:
    return CONFIDENCE.OCR_REFERENCE_MATCH, f"{hits[0].label} {hits[0].value} omnämnt i verifikatets beskrivning och beloppet stämmer"
  hint = next((ref for ref in hits if ref.counts_without_amount), None)
  if hint is not None:
    return (
      CONFIDENCE.REFERENCE_AMOUNT_MISMATCH,
      f"{hint.label} {hint.value} omnämnt i verifikatets beskrivning, men beloppet ({format_amount(amount)} {ctx.currency_text}) avviker från fakturans",
    )

  if not _label_allows(line_currency, ctx):
    return None

  exact_remaining = amounts_match_exact(amount, ctx.remaining_amount)
  exact_total = not exact_remaining and amounts_match_exact(amount, ctx.total)
  fuzzy_remaining = not exact_remaining and not exact_total and amounts_match_fuzzy(amount, ctx.remaining_amount)
  name_match = customer_name_matches(ctx.counterparty_name, description or "", None)
  name = ctx.counterparty_label

  if exact_remaining and name_match:
    confidence, reason = CONFIDENCE.EXACT_AMOUNT_CUSTOMER, f"Exakt belopp ({format_amount(amount)} {ctx.currency_text}) och {name} matchar"
  elif exact_remaining:
    confidence, reason = CONFIDENCE.EXACT_AMOUNT_ONLY, f"Exakt belopp ({format_amount(amount)} {ctx.currency_text})"
  elif exact_total and name_match:
    confidence, reason = CONFIDENCE.FUZZY_AMOUNT_CUSTOMER, f"Fakturans totalbelopp och {name} matchar"
  elif exact_total:
    confidence, reason = CONFIDENCE.FUZZY_AMOUNT_ONLY + 0.05, "Fakturans totalbelopp matchar"
  elif fuzzy_remaining and name_match:
    confidence, reason = CONFIDENCE.FUZZY_AMOUNT_CUSTOMER, f"Belopp nära (±1%) och {name} matchar"
  elif fuzzy_remaining:
    confidence, reason = CONFIDENCE.FUZZY_AMOUNT_ONLY, "Belopp nära (±1%)"
  elif ctx.include_shared and shareable and amount > ctx.remaining_amount + AMOUNT_TOLERANCE:
    # A payment of several debts: nothing but the person picking says it is this invoice's.
    base = _SHARED_VOUCHER_COUNTERPARTY_CONFIDENCE if name_match else _SHARED_VOUCHER_CONFIDENCE
    closeness = _due_date_closeness(iso_date(entry["entry_date"]), ctx.due_date, ctx.window_days)
    confidence = js_math_round((base + _SHARED_VOUCHER_PROXIMITY_SPAN * closeness) * 1000) / 1000
    left = f"Verifikationen har {format_amount(amount)} {ctx.currency_text} kvar, mer än fakturans belopp"
    reason = f"{left}: betalar den flera skulder länkas fakturans del{f'; {name} matchar' if name_match else ''}"
  else:
    return None

  if is_date_within_days(iso_date(entry["entry_date"]), ctx.due_date, 7):
    confidence = min(CONFIDENCE.OCR_REFERENCE_MATCH - 0.001, confidence + DATE_PROXIMITY_BUMP)
  return confidence, reason


def _label_allows(line_currency: str | None, ctx: VoucherScoreContext) -> bool:
  """The label guard. It is not what makes the amounts comparable (they arrive in the invoice's currency); it is a
  counterparty discriminator: a settlement line stamped with another document's currency belongs to another invoice."""
  return (line_currency if line_currency is not None else ctx.currency) == ctx.currency


# Confidence of a voucher offered only because a person named it by its number: a "weak match".
_NAMED_VOUCHER_CONFIDENCE = 0.5


def score_named_voucher_candidate(
  entry: Mapping[str, Any], amount: float, line_currency: str | None, ctx: VoucherScoreContext, *, shareable: bool = True
) -> VoucherScore | None:
  """Score a voucher a person named by its number. The ordinary scorer decides first; a voucher it would drop on the amount
  alone (a part payment, or a share without include_shared) is still offered, because the person asked for that very voucher
  and the link validator makes the final call. The label guard still holds."""
  scored = score_voucher_candidate(entry, amount, line_currency, ctx, shareable=shareable)
  if scored is not None:
    return scored
  if not _label_allows(line_currency, ctx):
    return None
  return _NAMED_VOUCHER_CONFIDENCE, f"Sökt på verifikationsnumret; verifikationen har {format_amount(amount)} {ctx.currency_text} kvar att koppla"


def sek_booked_reason(reason: str, sek_total: float) -> str:
  """The reason suffix of a voucher that settles through the SEK-booked fallback."""
  return f"{reason}; betalningen är bokförd i SEK ({format_amount(sek_total)} kr) och omräknad med fakturans kurs"


def rank_voucher_candidates[T: Mapping[str, Any]](candidates: Sequence[T], limit: int) -> list[T]:
  """Highest confidence first, then the earliest voucher; at most `limit`."""
  return sorted(candidates, key=lambda c: (-c["confidence"], c["entry_date"]))[:limit]


async def read_voucher(session: AsyncSession, company_id: Any, journal_entry_id: str) -> Mapping[str, Any] | None:
  """The company's voucher a link names, whatever its status; None when it is not there or cannot be read."""
  try:
    async with session.begin_nested():
      return (
        (
          await session.execute(
            text("""
              SELECT id::text AS id, voucher_series, voucher_number, entry_date, description, status, source_type, fiscal_period_id::text AS fiscal_period_id,
                     company_id::text AS company_id
                FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
            """),
            {"id": journal_entry_id, "c": str(company_id)},
          )
        )
        .mappings()
        .one_or_none()
      )
  except DBAPIError:
    return None


async def read_voucher_lines(session: AsyncSession, journal_entry_id: str) -> Sequence[Mapping[str, Any]]:
  # amount_in_currency is the ONLY column quoted in a foreign invoice's currency: without it every FX line would be
  # unconvertible and the validator would reject vouchers it should accept.
  try:
    async with session.begin_nested():
      return (
        (
          await session.execute(
            text(
              "SELECT account_number, debit_amount, credit_amount, currency, amount_in_currency FROM journal_entry_lines"
              + " WHERE journal_entry_id = CAST(:id AS uuid)"
            ),
            {"id": journal_entry_id},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError:
    return []
