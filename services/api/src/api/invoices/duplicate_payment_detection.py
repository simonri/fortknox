"""Port of src/lib/invoices/duplicate-payment-detection.ts: the posted verifikat that already book a bank row.

The 1:1 detector (detect_duplicate_payment_voucher) finds the one manual verifikation whose 19xx debit equals the bank
row in SEK within ±7 days and that nothing links yet; the API refuses the match unless the caller forces it. The set
detector (detect_explaining_voucher_set, and its batch form detect_explaining_voucher_sets for the reconciliation view)
finds up to four unlinked vouchers whose bank legs on the row's settlement account sum exactly to the row (a Bankgirot
aggregate of several invoices each marked paid by hand).

Comparisons happen in SEK: the ledger side is always SEK, the bank row is stated in SEK by
resolve_transaction_amount_sek (None when a foreign row carries no rate). Every detector fails open: a scan or
lookup that cannot be read answers None (or nothing), the booking RPCs keep the last word. The reads are the TS's
PostgREST queries; a failed one runs in a savepoint so it does not abort the caller's transaction.
"""

import math
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import EntryLinesQuery, fetch_entry_lines
from api.bookkeeping.rows import pg_row
from api.invoices.duplicate_payment_candidates import _date_ms, _iso_day
from api.money import js_math_round, js_round2, round_ore, round_ore_double, to_double
from api.reconciliation.covering_set import find_exact_covering_set
from api.transactions.booking_duplicate import resolve_transaction_amount_sek

# ± days around the transaction date considered "the same payment".
DATE_WINDOW_DAYS = 7

# BAS "kassa och bank" range. 1910-1919 = kassa, 1920-1949 = bank/giro.
BANK_ACCOUNT_LOW = 1910
BANK_ACCOUNT_HIGH = 1949

# ± days around the bank row considered "the same payment" for a set.
SET_DATE_WINDOW_DAYS = 7

# Largest set of vouchers offered as the explanation of one bank row.
EXPLAINING_SET_MAX_VOUCHERS = 4

DAY_MS = 24 * 3600 * 1000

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


async def detect_duplicate_payment_voucher(session: AsyncSession, args: Mapping[str, Any]) -> DuplicateVoucherCandidate | None:
  """detectDuplicatePaymentVoucher: the single most likely manual verifikation that already books this bank row, or
  None. `args`: {companyId, transactionId, transactionDate, transactionAmount (in transactionCurrency),
  transactionCurrency (None is SEK), transactionAmountSek?, transactionExchangeRate?}.

  Posted entries within ±DATE_WINDOW_DAYS with a 19xx debit of the row's SEK value (within 0.01; skipped, and the
  candidate flagged unverified, when the row has no SEK value), not storno/correction, not linked from another
  transaction or from a payment row that carries a bank transaction. Same date first, then closest by date."""
  company_id = str(args["companyId"])
  transaction_id = args["transactionId"]
  transaction_date = _date_text(args["transactionDate"])
  transaction_amount = _number(args["transactionAmount"])
  if js_math_round(abs(transaction_amount) * 100) == 0:
    return None

  # The bank line stated in SEK, or None when it cannot be. None disables the amount test below, it does not
  # short-circuit to "no duplicate".
  target_sek = resolve_transaction_amount_sek(
    {
      "amount": transaction_amount,
      "currency": args.get("transactionCurrency"),
      "amount_sek": args.get("transactionAmountSek"),
      "exchange_rate": args.get("transactionExchangeRate"),
    }
  )

  date_ms = _date_ms(transaction_date)
  if math.isnan(date_ms):
    return None
  low_date = _iso_day(date_ms - DATE_WINDOW_DAYS * DAY_MS)
  high_date = _iso_day(date_ms + DATE_WINDOW_DAYS * DAY_MS)

  try:
    lines = await fetch_entry_lines(
      session,
      entry_columns=_ENTRY_COLUMNS,
      line_columns="account_number, debit_amount",
      filter_entries=lambda q: q.eq("company_id", company_id).eq("status", "posted").gte("entry_date", low_date).lte("entry_date", high_date),
      filter_lines=lambda q: _bank_range(q).gt("debit_amount", 0),
      attach_entries_as="journal_entry",
    )
  except Exception:
    # Fail-open: a detection failure must not block the match.
    return None
  if not lines:
    return None

  # System-generated payment vouchers ARE valid duplicates to surface; only reversals and corrections are noise.
  bank_debits = [line for line in lines if line["journal_entry"]["source_type"] not in ("storno", "correction")]

  if target_sek is None:
    candidates = bank_debits
  else:
    candidates = [line for line in bank_debits if abs(js_math_round(_number(line["debit_amount"]) * 100) / 100 - target_sek) < 0.01]
  if not candidates:
    return None

  # Entries already linked to a bank transaction, directly or through a payment row that carries one. A payment row
  # with transaction_id NULL is a manual / Stripe settlement (#2019): the voucher stays a candidate. A failed lookup
  # reads as no links (the TS's `data ?? []`).
  entry_ids = [line["journal_entry"]["id"] for line in candidates]
  payment_links = await _select(
    session,
    f"SELECT journal_entry_id::text AS journal_entry_id, transaction_id::text AS transaction_id FROM invoice_payments {_LINK_WHERE}",
    {"c": company_id, "ids": entry_ids},
  )
  tx_links = await _select(
    session,
    f"SELECT id::text AS id, journal_entry_id::text AS journal_entry_id FROM transactions {_LINK_WHERE}",
    {"c": company_id, "ids": entry_ids},
  )

  linked_ids: set[str] = set()
  for row in payment_links or []:
    if row["journal_entry_id"] and row["transaction_id"]:
      linked_ids.add(row["journal_entry_id"])
  for row in tx_links or []:
    # The caller's own row may already point at the entry on a retry: it does not count.
    if row["journal_entry_id"] and row["id"] != transaction_id:
      linked_ids.add(row["journal_entry_id"])

  unlinked = [line for line in candidates if line["journal_entry"]["id"] not in linked_ids]
  if not unlinked:
    return None

  unlinked.sort(key=lambda line: abs(_date_ms(line["journal_entry"]["entry_date"]) - date_ms))
  best = unlinked[0]
  entry = best["journal_entry"]
  same_date = entry["entry_date"] == transaction_date

  return {
    "journal_entry_id": entry["id"],
    "voucher_label": _voucher_label(entry),
    "entry_date": entry["entry_date"],
    "description": entry["description"],
    "amount": js_round2(_number(best["debit_amount"])),
    "bank_account_number": best["account_number"],
    # When the amount test never ran, the reason must say so.
    "reason": "date_window_only" if target_sek is None else "exact_amount_same_date" if same_date else "exact_amount_within_window",
    "amount_verified": target_sek is not None,
    "unverified_reason": "transaction_missing_sek_value" if target_sek is None else None,
  }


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
  session: AsyncSession, *, company_id: str, low_date: str, high_date: str, bank_account_number: str | None, inbound: bool | None
) -> list[dict[str, Any]]:
  """Posted legs on the settlement account (or the whole 19xx range) dated within [low_date, high_date]. `inbound`
  True fetches debits, False credits, None both. Raises when the read fails; callers fail open."""
  account = (bank_account_number or "").strip() or None

  def filter_lines(q: EntryLinesQuery) -> EntryLinesQuery:
    scoped = q.eq("account_number", account) if account else _bank_range(q)
    if inbound is None:
      return scoped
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
  """detectExplainingVoucherSets: the set detector over MANY rows of one settlement account with one ledger scan
  (#2293). `args`: {companyId, bankAccountNumber, transactions: [{id, date, amount, currency, amount_sek?,
  exchange_rate?}]}. Per row exactly detect_explaining_voucher_set's verdict, but a voucher explains at most ONE row
  per call: rows are assigned greedily (same-date sets first, then smaller sets, then older rows, then id), and a row
  whose set was partly consumed is searched again. Rows that cannot be stated in SEK or carry no amount are skipped;
  a failed scan or link lookup answers nothing."""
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

  try:
    legs = await _fetch_bank_legs(
      session, company_id=company_id, low_date=low_date, high_date=high_date, bank_account_number=args.get("bankAccountNumber"), inbound=None
    )
  except Exception:
    return result
  entry_ids = list(dict.fromkeys(leg["journal_entry"]["id"] for leg in legs if not _is_scaffolding_entry(leg["journal_entry"]["source_type"])))
  if not entry_ids:
    return result

  linked_ids = await _fetch_explained_voucher_ids(session, company_id, entry_ids, {row["id"] for row, _ in prepared})
  if linked_ids is None:
    return result

  consumed: set[str] = set()

  def search(row: Mapping[str, Any], target: _SetTarget) -> ExplainingVoucherSet | None:
    pool = [c for c in _collect_set_candidates(legs, target).values() if c["journal_entry_id"] not in linked_ids and c["journal_entry_id"] not in consumed]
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
  so does a failed read (a failed cash-account lookup must not widen the scan to every 19xx account)."""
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

  bank_account_number: str | None = None
  if row.get("cash_account_id"):
    cash_accounts = await _select(
      session,
      "SELECT ledger_account FROM cash_accounts WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
      {"id": str(row["cash_account_id"]), "c": company},
    )
    if cash_accounts is None:
      return None
    bank_account_number = cash_accounts[0]["ledger_account"] if cash_accounts else None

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
