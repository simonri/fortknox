"""Port of src/lib/invoices/duplicate-payment-detection.ts: the posted verifikat that already book a bank row.

The 1:1 detector (detect_duplicate_payment_voucher) is the booking guard's ledger detector
(detect_ledger_duplicate_voucher), adapted to this door's candidate shape: one rule for "a voucher already books this
movement". The API refuses the match unless the caller forces it. The set
detector (detect_explaining_voucher_set, and its batch form detect_explaining_voucher_sets for the reconciliation view)
finds up to four unlinked vouchers whose bank legs on the row's settlement account sum exactly to the row (a Bankgirot
aggregate of several invoices each marked paid by hand).

Comparisons happen in SEK: the ledger side is always SEK, the bank row is stated in SEK by
resolve_transaction_amount_sek (None when a foreign row carries no rate). A ledger scan that cannot be read fails open
(None, or nothing): the booking RPCs keep the last word. A failed cash-account or claim lookup raises, so the caller's
detection-failure path runs instead of a widened scan. The reads are the TS's PostgREST queries; a failed one runs in a
savepoint so it does not abort the caller's transaction.
"""

import math
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict, cast

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import EntryLinesQuery, fetch_entry_lines
from api.bookkeeping.rows import pg_row
from api.invoices.duplicate_payment_candidates import _date_ms, _iso_day
from api.money import from_double, js_math_round, round_ore, round_ore_double, to_double
from api.reconciliation.covering_set import find_exact_covering_set
from api.transactions.booking_duplicate import detect_ledger_duplicate_voucher, resolve_transaction_amount_sek
from api.transactions.unexplained_bank_legs import get_unexplained_bank_legs

# BAS "kassa och bank" range. 1910-1919 = kassa, 1920-1949 = bank/giro.
BANK_ACCOUNT_LOW = 1910
BANK_ACCOUNT_HIGH = 1949

# ± days around the bank row considered "the same payment" for a set.
SET_DATE_WINDOW_DAYS = 7

# Largest set of vouchers offered as the explanation of one bank row.
EXPLAINING_SET_MAX_VOUCHERS = 4

DAY_MS = 24 * 3600 * 1000

# Most vouchers the supplier reading skips as claimed before it stops looking.
_CLAIMED_SKIP_LIMIT = 5

# Where an invoice names the verifikat that books it.
_VOUCHER_CLAIMS = (
  ("supplier_invoice_payments", "journal_entry_id"),
  ("supplier_invoices", "payment_journal_entry_id"),
  ("supplier_invoices", "registration_journal_entry_id"),
  ("invoice_payments", "journal_entry_id"),
)

# Max journal_entry ids per link-anchor lookup (the TS's `.in()` URL bound).
LINK_LOOKUP_CHUNK = 100

_LINK_WHERE = "WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = ANY(CAST(:ids AS uuid[]))"

_TRANSACTION_FOR_EXPLAINING_SQL = (
  "SELECT id, date, amount, currency, amount_sek, exchange_rate, cash_account_id, journal_entry_id"
  + " FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"
)

_ENTRY_COLUMNS = "id, entry_date, description, voucher_series, voucher_number, status, source_type, company_id"


class DuplicateVoucherCandidate(TypedDict):
  journal_entry_id: str
  voucher_label: str
  entry_date: str
  description: str | None
  # The voucher leg's SEK debit. Never the bank line's own (possibly foreign) amount.
  amount: Decimal
  bank_account_number: str
  # `exact_amount_*`: the SEK amounts were compared and matched within 0.01; `date_window_only`: the amount test never
  # ran (the bank line has no SEK value) and the candidate rests on date + bank account + unlinked-ness alone.
  reason: Literal["exact_amount_same_date", "exact_amount_within_window", "date_window_only"]
  amount_verified: bool
  unverified_reason: Literal["transaction_missing_sek_value"] | None


class ExplainingVoucher(TypedDict):
  journal_entry_id: str
  voucher_label: str
  voucher_series: str | None
  voucher_number: int | None
  entry_date: str
  description: str | None
  source_type: str | None
  # The voucher's bank leg in SEK, positive, in the bank row's direction.
  amount: Decimal
  bank_account_number: str


class ExplainingVoucherSet(TypedDict):
  # One to EXPLAINING_SET_MAX_VOUCHERS vouchers, closest in date first.
  vouchers: list[ExplainingVoucher]
  # SEK sum of the legs: equals the bank row stated in SEK, to the öre.
  total: Decimal
  bank_account_number: str
  # True when every voucher is dated on the bank row's date.
  same_date: bool


class ExplainingSetBatchRow(TypedDict):
  id: str
  date: str
  amount: Any
  currency: str | None
  amount_sek: NotRequired[Any]
  exchange_rate: NotRequired[Any]


class _SetTarget(TypedDict):
  target_sek: Decimal
  # Money in: the voucher DEBITS the bank account. Money out: it CREDITS it.
  inbound: bool
  date_ms: float
  low_date: str
  high_date: str


def _date_text(value: Any) -> str:
  return value.isoformat() if isinstance(value, date) else str(value)


def _number(value: Any) -> float:
  """`Number(value)`: null reads 0, an unparseable string NaN."""
  if value is None:
    return 0.0
  try:
    return to_double(value)
  except (ArithmeticError, ValueError, TypeError):
    return math.nan


async def _select(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]] | None:
  """One PostgREST read as the TS saw it: the rows, or None where the request resolved with `{ data: null, error }`."""
  try:
    async with session.begin_nested():
      rows = (await session.execute(text(sql), params)).mappings().all()
  except DBAPIError:
    return None
  return [pg_row(row) for row in rows]


def _bank_range(q: EntryLinesQuery) -> EntryLinesQuery:
  return q.gte("account_number", str(BANK_ACCOUNT_LOW)).lte("account_number", str(BANK_ACCOUNT_HIGH))


async def resolve_cash_account_ledger(session: AsyncSession, company_id: Any, cash_account_id: Any) -> tuple[bool, str | None]:
  """resolveCashAccountLedger: (ok, the ledger account the bank row settles on). The account is None when the row has
  no cash account (the detectors then scan the whole 19xx range); ok is False when the lookup failed, and both
  detectors raise on it."""
  if not cash_account_id:
    return True, None
  rows = await _select(
    session,
    "SELECT ledger_account FROM cash_accounts WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": str(cash_account_id), "c": str(company_id)},
  )
  if rows is None:
    return False, None
  return True, rows[0]["ledger_account"] if rows else None


async def detect_duplicate_payment_voucher(
  session: AsyncSession, args: Mapping[str, Any], opts: Mapping[str, Any] | None = None
) -> DuplicateVoucherCandidate | None:
  """detectDuplicatePaymentVoucher: the single most likely verifikation that already books this bank row, or None.
  `args`: {companyId, transactionId, transactionDate, transactionAmount (in transactionCurrency), transactionCurrency
  (None is SEK), transactionAmountSek?, transactionExchangeRate?, bankAccountNumber?, cashAccountId?}. The settlement
  account is `bankAccountNumber` when given, else resolved from `cashAccountId`; a failed lookup raises.

  `opts.skipClaimed` is the supplier match's reading (accounted#58): a voucher that is already the payment or
  registration verifikat of a supplier invoice, pays a customer invoice, or is linked to any bank row (the twin rule
  included) is skipped and the next candidate looked for. A failed claim read raises."""
  company_id = str(args["companyId"])
  transaction_date = _date_text(args["transactionDate"])

  bank_account_number = (args.get("bankAccountNumber") or "").strip() or None
  if "bankAccountNumber" not in args and args.get("cashAccountId"):
    ok, ledger = await resolve_cash_account_ledger(session, company_id, args["cashAccountId"])
    if not ok:
      raise RuntimeError("duplicate-payment check: cash account lookup failed")
    bank_account_number = (ledger or "").strip() or None

  target = {
    "id": str(args["transactionId"]),
    "date": transaction_date,
    "amount": args["transactionAmount"],
    "currency": args.get("transactionCurrency"),
    "amount_sek": args.get("transactionAmountSek"),
    "exchange_rate": args.get("transactionExchangeRate"),
    "cash_account_id": args.get("cashAccountId"),
    "settlement_account": bank_account_number,
  }
  skip_claimed = bool((opts or {}).get("skipClaimed"))
  candidate = await detect_ledger_duplicate_voucher(session, company_id, target)
  skipped: list[str] = []
  while (
    candidate is not None
    and skip_claimed
    and (candidate["transaction_id"] is not None or await _is_claimed_voucher(session, company_id, candidate["journal_entry_id"]))
  ):
    if len(skipped) >= _CLAIMED_SKIP_LIMIT:
      return None
    skipped.append(candidate["journal_entry_id"])
    candidate = await detect_ledger_duplicate_voucher(session, company_id, target, {"excludeJournalEntryIds": skipped})
  if candidate is None:
    return None

  reason: Literal["exact_amount_same_date", "exact_amount_within_window", "date_window_only"]
  if not candidate["amount_verified"]:
    # The amount test never ran, and the reason must say so.
    reason = "date_window_only"
  else:
    reason = "exact_amount_same_date" if candidate["entry_date"] == transaction_date else "exact_amount_within_window"
  return {
    "journal_entry_id": candidate["journal_entry_id"],
    "voucher_label": candidate["voucher_label"],
    "entry_date": candidate["entry_date"],
    "description": candidate["description"],
    # A ledger candidate's amount is the matched leg's SEK figure, always set.
    "amount": from_double(candidate["amount"] or 0),
    "bank_account_number": candidate["account_number"] or bank_account_number or "",
    "reason": reason,
    "amount_verified": candidate["amount_verified"],
    "unverified_reason": cast(Literal["transaction_missing_sek_value"] | None, candidate["unverified_reason"]),
  }


async def _is_claimed_voucher(session: AsyncSession, company_id: str, journal_entry_id: str) -> bool:
  """Whether a verifikat is already an invoice's booking: the payment or registration verifikat of a supplier invoice,
  or a customer invoice payment."""
  reads = [
    await _select(
      session,
      f"SELECT id::text AS id FROM {table} WHERE company_id = CAST(:c AS uuid) AND {column} = CAST(:je AS uuid) LIMIT 1",
      {"c": company_id, "je": journal_entry_id},
    )
    for table, column in _VOUCHER_CLAIMS
  ]
  if any(read is None for read in reads):
    raise RuntimeError("duplicate-payment check: voucher claim lookup failed")
  return any(reads)


def _voucher_label(entry: Mapping[str, Any]) -> str:
  series = entry.get("voucher_series")
  number = entry.get("voucher_number")
  return f"{'A' if series is None else series}{'' if number is None else number}"


# ── Explaining voucher SET: one bank row, one or several vouchers ──


def _is_scaffolding_entry(source_type: str | None) -> bool:
  """Reversals, corrections and opening balances are bookkeeping scaffolding, never the payment itself."""
  return source_type in ("storno", "correction", "opening_balance")


def _prepare_set_target(
  transaction_date: Any, transaction_amount: float, transaction_currency: str | None, amount_sek: Any = None, exchange_rate: Any = None
) -> _SetTarget | None:
  """The row's SEK target, direction and ±window; None when it cannot take part (no amount, no SEK value: a set
  cannot be summed in an unknown unit, or an invalid date)."""
  if js_math_round(abs(transaction_amount) * 100) == 0:
    return None
  signed_sek = resolve_transaction_amount_sek(
    {"amount": transaction_amount, "currency": transaction_currency, "amount_sek": amount_sek, "exchange_rate": exchange_rate}
  )
  if signed_sek is None:
    return None
  target_sek = round_ore(abs(signed_sek))
  if target_sek == 0:
    return None
  date_ms = _date_ms(_date_text(transaction_date))
  if math.isnan(date_ms):
    return None
  return {
    "target_sek": target_sek,
    "inbound": transaction_amount > 0,
    "date_ms": date_ms,
    "low_date": _iso_day(date_ms - SET_DATE_WINDOW_DAYS * DAY_MS),
    "high_date": _iso_day(date_ms + SET_DATE_WINDOW_DAYS * DAY_MS),
  }


async def _fetch_bank_legs(
  session: AsyncSession, *, company_id: str, low_date: str, high_date: str, bank_account_number: str | None, inbound: bool
) -> list[dict[str, Any]]:
  """Posted legs on the settlement account (or the whole 19xx range) dated within [low_date, high_date]. `inbound`
  True fetches debits, False credits. Raises when the read fails; callers fail open."""
  account = (bank_account_number or "").strip() or None

  def filter_lines(q: EntryLinesQuery) -> EntryLinesQuery:
    scoped = q.eq("account_number", account) if account else _bank_range(q)
    return scoped.gt("debit_amount", 0) if inbound else scoped.gt("credit_amount", 0)

  return await fetch_entry_lines(
    session,
    entry_columns=_ENTRY_COLUMNS,
    line_columns="account_number, debit_amount, credit_amount",
    filter_entries=lambda q: q.eq("company_id", company_id).eq("status", "posted").gte("entry_date", low_date).lte("entry_date", high_date),
    filter_lines=filter_lines,
    attach_entries_as="journal_entry",
  )


def _collect_set_candidates(legs: Sequence[Mapping[str, Any]], target: _SetTarget) -> dict[str, dict[str, Any]]:
  """The candidates for ONE bank row from legs already fetched: one per voucher and account. Two legs of a voucher on
  the same account are summed; a voucher touching two bank accounts keeps its largest leg. Legs outside the row's
  window, in the wrong direction or on scaffolding entries never take part."""
  by_entry: dict[str, dict[str, Any]] = {}
  for leg in legs:
    entry = leg["journal_entry"]
    if _is_scaffolding_entry(entry["source_type"]):
      continue
    if entry["entry_date"] < target["low_date"] or entry["entry_date"] > target["high_date"]:
      continue
    raw = leg["debit_amount"] if target["inbound"] else leg["credit_amount"]
    amount = round_ore_double(_number(raw))
    if not amount > 0:
      continue
    existing = by_entry.get(entry["id"])
    if existing is not None and existing["bank_account_number"] == leg["account_number"]:
      existing["amount"] = round_ore_double(existing["amount"] + amount)
      continue
    if existing is not None and existing["amount"] >= amount:
      continue
    entry_ms = _date_ms(entry["entry_date"])
    by_entry[entry["id"]] = {
      "id": entry["id"],
      "journal_entry_id": entry["id"],
      "voucher_label": _voucher_label(entry),
      "voucher_series": entry["voucher_series"],
      "voucher_number": entry["voucher_number"],
      "entry_date": entry["entry_date"],
      "description": entry["description"],
      "source_type": entry["source_type"],
      "amount": amount,
      "bank_account_number": leg["account_number"],
      "date_distance_days": SET_DATE_WINDOW_DAYS if math.isnan(entry_ms) else js_math_round(abs(entry_ms - target["date_ms"]) / DAY_MS),
    }
  return by_entry


async def _fetch_explained_voucher_ids(session: AsyncSession, company_id: str, entry_ids: list[str], own_transaction_ids: set[str]) -> set[str] | None:
  """Voucher ids a bank transaction already explains, through any of the three anchors isTransactionBooked reads
  (transactions.journal_entry_id, a customer or supplier payment row carrying a bank transaction, a
  transaction_voucher_links row). A payment row WITHOUT a bank transaction keeps the voucher in play (#2019). Rows in
  `own_transaction_ids` never count. None when any lookup fails: reading that as "no links" would offer a voucher a
  bank row already settles."""
  linked_ids: set[str] = set()
  params_base = {"c": company_id}
  for i in range(0, len(entry_ids), LINK_LOOKUP_CHUNK):
    params = {**params_base, "ids": entry_ids[i : i + LINK_LOOKUP_CHUNK]}
    where = _LINK_WHERE
    payment_links = await _select(
      session, f"SELECT journal_entry_id::text AS journal_entry_id, transaction_id::text AS transaction_id FROM invoice_payments {where}", params
    )
    supplier_payment_links = await _select(
      session, f"SELECT journal_entry_id::text AS journal_entry_id, transaction_id::text AS transaction_id FROM supplier_invoice_payments {where}", params
    )
    tx_links = await _select(session, f"SELECT id::text AS id, journal_entry_id::text AS journal_entry_id FROM transactions {where}", params)
    junction_links = await _select(session, f"SELECT journal_entry_id::text AS journal_entry_id FROM transaction_voucher_links {where}", params)
    if payment_links is None or supplier_payment_links is None or tx_links is None or junction_links is None:
      return None
    for row in [*payment_links, *supplier_payment_links]:
      if row["journal_entry_id"] and row["transaction_id"]:
        linked_ids.add(row["journal_entry_id"])
    for row in tx_links:
      if row["journal_entry_id"] and row["id"] not in own_transaction_ids:
        linked_ids.add(row["journal_entry_id"])
    for row in junction_links:
      if row["journal_entry_id"]:
        linked_ids.add(row["journal_entry_id"])
  return linked_ids


def _pick_explaining_set(pool: list[dict[str, Any]], target_sek: Decimal, transaction_date: str) -> ExplainingVoucherSet | None:
  """The best set on one settlement account (sets never mix accounts): accounts in order, then
  find_exact_covering_set's order (smallest set, then closest in date)."""
  for account_number in sorted({c["bank_account_number"] for c in pool}):
    found = find_exact_covering_set(target_sek, [c for c in pool if c["bank_account_number"] == account_number], max_size=EXPLAINING_SET_MAX_VOUCHERS)
    if not found:
      continue
    ordered = sorted(found, key=lambda c: (c["date_distance_days"], c["entry_date"]))
    vouchers: list[ExplainingVoucher] = [
      {
        "journal_entry_id": c["journal_entry_id"],
        "voucher_label": c["voucher_label"],
        "voucher_series": c["voucher_series"],
        "voucher_number": c["voucher_number"],
        "entry_date": c["entry_date"],
        "description": c["description"],
        "source_type": c["source_type"],
        "amount": round_ore(c["amount"]),
        "bank_account_number": c["bank_account_number"],
      }
      for c in ordered
    ]
    return {
      "vouchers": vouchers,
      "total": target_sek,
      "bank_account_number": account_number,
      "same_date": all(v["entry_date"] == transaction_date for v in vouchers),
    }
  return None


async def detect_explaining_voucher_set(session: AsyncSession, args: Mapping[str, Any]) -> ExplainingVoucherSet | None:
  """detectExplainingVoucherSet: the vouchers that already book this bank row, allowing several of them (an exact
  öre sum of at most four unlinked bank legs in the row's direction, on `args.bankAccountNumber` or the whole 19xx
  range, within ±7 days). `args` as detect_duplicate_payment_voucher's plus bankAccountNumber?. None when nothing
  explains it, or when it cannot be judged (fails open)."""
  transaction_date = _date_text(args["transactionDate"])
  target = _prepare_set_target(
    transaction_date, _number(args["transactionAmount"]), args.get("transactionCurrency"), args.get("transactionAmountSek"), args.get("transactionExchangeRate")
  )
  if target is None:
    return None
  company_id = str(args["companyId"])

  try:
    legs = await _fetch_bank_legs(
      session,
      company_id=company_id,
      low_date=target["low_date"],
      high_date=target["high_date"],
      bank_account_number=args.get("bankAccountNumber"),
      inbound=target["inbound"],
    )
  except Exception:
    # Fail-open like the 1:1 detector: a detection failure must not block a booking.
    return None
  if not legs:
    return None

  candidates = _collect_set_candidates(legs, target)
  if not candidates:
    return None

  linked_ids = await _fetch_explained_voucher_ids(session, company_id, list(candidates), {str(args["transactionId"])})
  if linked_ids is None:
    return None

  pool = [c for c in candidates.values() if c["journal_entry_id"] not in linked_ids]
  if not pool:
    return None
  return _pick_explaining_set(pool, target["target_sek"], transaction_date)


async def detect_explaining_voucher_sets(session: AsyncSession, args: Mapping[str, Any]) -> dict[str, ExplainingVoucherSet]:
  """detectExplainingVoucherSets: the set detector over MANY rows of one settlement account with one ledger read
  (#2293). `args`: {companyId, bankAccountNumber, transactions: [{id, date, amount, currency, amount_sek?,
  exchange_rate?}]}. Per row exactly detect_explaining_voucher_set's verdict, but a voucher explains at most ONE row
  per call: rows are assigned greedily (same-date sets first, then smaller sets, then older rows, then id), and a row
  whose set was partly consumed is searched again. Rows that cannot be stated in SEK or carry no amount are skipped;
  a failed read answers nothing."""
  result: dict[str, ExplainingVoucherSet] = {}
  company_id = str(args["companyId"])

  prepared: list[tuple[dict[str, Any], _SetTarget]] = []
  for row in args["transactions"]:
    target = _prepare_set_target(row["date"], _number(row["amount"]), row.get("currency"), row.get("amount_sek"), row.get("exchange_rate"))
    if target is not None:
      prepared.append(({**row, "id": str(row["id"]), "date": _date_text(row["date"])}, target))
  if not prepared:
    return result

  low_date = min(target["low_date"] for _, target in prepared)
  high_date = max(target["high_date"] for _, target in prepared)

  # The legs nothing explains yet, in one read: _fetch_bank_legs' window and account filter without the scaffolding
  # verifikat and every verifikat _fetch_explained_voucher_ids would report as explained.
  try:
    async with session.begin_nested():
      rows = await get_unexplained_bank_legs(
        session,
        company_id,
        (args.get("bankAccountNumber") or "").strip() or None,
        date.fromisoformat(low_date),
        date.fromisoformat(high_date),
        [row["id"] for row, _ in prepared],
      )
  except Exception:
    return result
  legs = [
    {
      "account_number": r["account_number"],
      "debit_amount": r["debit_amount"],
      "credit_amount": r["credit_amount"],
      "journal_entry": {
        "id": str(r["journal_entry_id"]),
        "entry_date": _date_text(r["entry_date"]),
        "description": r["description"],
        "voucher_series": r["voucher_series"],
        "voucher_number": r["voucher_number"],
        "source_type": r["source_type"],
      },
    }
    for r in rows
  ]
  if not legs:
    return result

  consumed: set[str] = set()

  def search(row: Mapping[str, Any], target: _SetTarget) -> ExplainingVoucherSet | None:
    pool = [c for c in _collect_set_candidates(legs, target).values() if c["journal_entry_id"] not in consumed]
    return None if not pool else _pick_explaining_set(pool, target["target_sek"], row["date"])

  # Every row against the whole pool first, then the strongest claims settle first.
  claims: list[tuple[dict[str, Any], _SetTarget, ExplainingVoucherSet]] = []
  for row, target in prepared:
    found = search(row, target)
    if found is not None:
      claims.append((row, target, found))
  claims.sort(key=lambda claim: (-int(claim[2]["same_date"]), len(claim[2]["vouchers"]), claim[0]["date"], claim[0]["id"]))
  for row, target, claimed in claims:
    found = search(row, target) if any(v["journal_entry_id"] in consumed for v in claimed["vouchers"]) else claimed
    if found is None:
      continue
    result[row["id"]] = found
    for v in found["vouchers"]:
      consumed.add(v["journal_entry_id"])
  return result


async def detect_explaining_voucher_set_for_transaction(
  session: AsyncSession, company_id: Any, transaction: str | Mapping[str, Any]
) -> ExplainingVoucherSet | None:
  """detectExplainingVoucherSetForTransaction: resolve the row's settlement account from its cash account and run the
  set detector. `transaction` is the id (one fetch) or the row {id, date, amount, currency, amount_sek?,
  exchange_rate?, cash_account_id?, journal_entry_id?}. A row that already carries a live pointer answers None, and
  so does a failed read of the row. A failed cash-account lookup raises: without the account the scan would widen to
  every 19xx account, an unverified answer."""
  company = str(company_id)
  row: Mapping[str, Any] | None
  if isinstance(transaction, str):
    rows = await _select(
      session,
      _TRANSACTION_FOR_EXPLAINING_SQL,
      {"id": transaction, "c": company},
    )
    if rows is None:
      return None
    row = rows[0] if rows else None
  else:
    row = transaction
  if not row or row.get("journal_entry_id"):
    return None

  ok, bank_account_number = await resolve_cash_account_ledger(session, company, row.get("cash_account_id"))
  if not ok:
    raise RuntimeError("explaining-voucher check: cash account lookup failed")

  return await detect_explaining_voucher_set(
    session,
    {
      "companyId": company,
      "transactionId": str(row["id"]),
      "transactionDate": row["date"],
      "transactionAmount": row["amount"],
      "transactionCurrency": row.get("currency"),
      "transactionAmountSek": row.get("amount_sek"),
      "transactionExchangeRate": row.get("exchange_rate"),
      "bankAccountNumber": bank_account_number,
    },
  )
