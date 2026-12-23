"""What a staged reconciliation_match links, in the reviewer's terms (port of src/lib/reconciliation/pair-preview.ts,
crm#1147).

The staged pairs are ids only (outside rows and verifikat), which is what the commit executor needs and nothing an
approver can check. This reads, once at staging, the facts behind every pair (each outside row's date, text and amount;
the verifikat's number, date, text and what it holds on the reconciled account) so the stored preview states which rows
go to which verifikat and whether the amounts agree.

Display facts only. Whether a pair may be linked is decided by match_pairs (the dry run before staging, and again when
the operation is approved); nothing here is read back by the executor.
"""

from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any, NotRequired, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db_error import db_error
from api.common.invariants.uuid import is_uuid
from api.common.utils import chunk
from api.money import round_ore
from api.reconciliation import db
from api.reconciliation.schemas import parse_account_key
from api.skatteverket import service as skatteverket

PAIR_PREVIEW_MAX_PAIRS = 50
"""Pairs described in one preview; the rest are counted, not listed."""

PAIR_PREVIEW_MAX_ROWS = 20
"""Outside rows listed per pair; the pair's count and sum always cover all of them."""

READ_CHUNK = 100


class PairPreviewRow(TypedDict):
  # transaction_id (bank) or skattekonto_transaction_id.
  external_id: str
  date: str
  text: str
  # The outside party's sign: positive is money into the account (a debit on it).
  amount: Decimal
  # Bank rows in another currency than SEK.
  currency: NotRequired[str]


class PairPreviewEntry(TypedDict):
  journal_entry_id: str
  voucher_series: str | None
  voucher_number: int | None
  entry_date: str
  description: str
  # The verifikat's lines on the reconciled ledger account, summed per side.
  account_debit: Decimal
  account_credit: Decimal
  # Bank 1:N split: the slice of the row this verifikat settles.
  allocated_amount: NotRequired[Any]


class PairPreview(TypedDict):
  # The pair's outside rows, oldest first, at most PAIR_PREVIEW_MAX_ROWS.
  rows: list[PairPreviewRow]
  # How many outside rows the pair links, also those not listed.
  row_count: int
  # Sum of all the pair's rows; None when they are not in one currency.
  rows_total: Decimal | None
  # The rows' currency when it is not SEK.
  rows_currency: NotRequired[str]
  entries: list[PairPreviewEntry]
  # Skattekonto: rows linked to the verifikat before this pair, and their sum.
  already_linked_count: NotRequired[int]
  already_linked_total: NotRequired[Decimal]
  # Skattekonto: what the verifikat holds on the account beyond every row linked to it once this pair is linked (ledger
  # sign), from the dry run. 0 says the rows explain the verifikat's whole movement on the account.
  remainder_amount: NotRequired[Decimal]


class MatchPairsPreview(TypedDict):
  # The ledger account the pairs are linked on: the skattekonto account (1630, or 2012 for an enskild firma that runs it
  # there), or the bank account's BAS account.
  ledger_account: str
  pair_details: list[PairPreview]
  # Pairs with outside rows beyond PAIR_PREVIEW_MAX_PAIRS: staged, not described.
  pair_details_omitted: int


def _sum_ore(values: Iterable[Any]) -> Decimal:
  return round_ore(sum((round_ore(db.num(v)) for v in values), Decimal(0)))


async def _read(session: AsyncSession, sql: str, params: Mapping[str, Any], context: str) -> list[dict[str, Any]]:
  found, error = await db.attempt(session, lambda: db.rows(session, sql, params))
  if error is not None:
    raise db_error(error, context) from error
  return found or []


async def _read_outside_rows(session: AsyncSession, company_id: Any, kind: str, row_ids: list[str]) -> dict[str, dict[str, Any]]:
  sql = (
    """
    SELECT id, date, COALESCE(NULLIF(description, ''), merchant_name, '') AS text, amount, COALESCE(NULLIF(currency, ''), 'SEK') AS currency
      FROM transactions WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))
    """
    if kind == "bank"
    else """
    SELECT id, transaktionsdatum AS date, COALESCE(transaktionstext, '') AS text, belopp_skatteverket AS amount, 'SEK' AS currency
      FROM skattekonto_transactions WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))
    """
  )
  rows: dict[str, dict[str, Any]] = {}
  for part in chunk(row_ids, READ_CHUNK):
    for row in await _read(session, sql, {"c": str(company_id), "ids": part}, "Kunde inte läsa raderna"):
      rows[row["id"]] = {**row, "amount": round_ore(db.num(row["amount"]))}
  return rows


async def _read_entries(session: AsyncSession, company_id: Any, ledger_account: str, part: list[str]) -> list[dict[str, Any]]:
  """The verifikat, each with its debit and credit amounts on `ledger_account`."""
  return await _read(
    session,
    """
    SELECT e.id, e.voucher_series, e.voucher_number, e.entry_date, e.description, l.debits, l.credits
      FROM journal_entries e
      CROSS JOIN LATERAL (
        SELECT COALESCE(array_agg(jl.debit_amount), '{}') AS debits, COALESCE(array_agg(jl.credit_amount), '{}') AS credits
          FROM journal_entry_lines jl WHERE jl.journal_entry_id = e.id AND jl.account_number = :account
      ) l
     WHERE e.company_id = CAST(:c AS uuid) AND e.id = ANY(CAST(:ids AS uuid[]))
    """,
    {"c": str(company_id), "ids": part, "account": ledger_account},
    "Kunde inte läsa verifikaten",
  )


def _entry_preview(entry: Mapping[str, Any], allocations: Sequence[Mapping[str, Any]]) -> PairPreviewEntry:
  preview: PairPreviewEntry = {
    "journal_entry_id": entry["id"],
    "voucher_series": entry["voucher_series"],
    "voucher_number": entry["voucher_number"],
    "entry_date": entry["entry_date"],
    "description": entry["description"] or "",
    "account_debit": _sum_ore(entry["debits"]),
    "account_credit": _sum_ore(entry["credits"]),
  }
  allocated = next((a.get("amount") for a in allocations if a["journal_entry_id"] == entry["id"]), None)
  if allocated is not None:
    preview["allocated_amount"] = allocated
  return preview


def _row_preview(row: Mapping[str, Any]) -> PairPreviewRow:
  preview: PairPreviewRow = {"external_id": row["id"], "date": row["date"], "text": row["text"], "amount": row["amount"]}
  if row["currency"] != "SEK":
    preview["currency"] = row["currency"]
  return preview


async def describe_match_pairs(
  session: AsyncSession,
  company_id: Any,
  account_key: str,
  pairs: Sequence[Mapping[str, Any]],
  *,
  remainders: Mapping[str, Decimal] | None = None,
) -> MatchPairsPreview | None:
  """describeMatchPairs: the staged pairs that carry outside rows. A pair of verifikat settled against each other has
  none and is described by the dry run's own `settled` list, so it is left out here. `remainders`: per verifikat, what
  the dry run says it keeps on the account after its pair (0 when nothing).

  None when the pairs cannot be described in full (an unknown account, or a row or verifikat that could not be read): a
  preview that lists some of a pair's rows under a sum of all of them would mislead, and the caller then stages without
  details. A failed read raises, and leaves the caller's transaction usable."""
  parsed = parse_account_key(account_key)
  if parsed is None or parsed.kind == "manual":
    return None

  with_rows = [p for p in pairs if p.get("external_ids") and p.get("journal_entry_ids")]
  described = with_rows[:PAIR_PREVIEW_MAX_PAIRS]
  if not described:
    return None

  if parsed.kind == "skattekonto":
    ledger_account = await skatteverket.resolve_skattekonto_account(session, company_id)
  else:
    accounts = await _read(
      session,
      "SELECT ledger_account FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
      {"c": str(company_id), "id": parsed.cash_account_id},
      "Kunde inte läsa bankkontot",
    )
    if not accounts or not accounts[0]["ledger_account"]:
      return None
    ledger_account = accounts[0]["ledger_account"]

  row_ids = list(dict.fromkeys(i for p in described for i in p["external_ids"]))
  entry_ids = list(dict.fromkeys(i for p in described for i in p["journal_entry_ids"]))
  # A malformed id would fail the whole read (22P02); the dry run has already refused such a pair, so reaching here with
  # one means nothing to describe.
  if not all(is_uuid(i) for i in [*row_ids, *entry_ids]):
    return None

  rows = await _read_outside_rows(session, company_id, parsed.kind, row_ids)
  entries: dict[str, dict[str, Any]] = {}
  # Skattekonto: the amounts of the rows already linked to each verifikat.
  already_linked: dict[str, list[Any]] = {}
  for part in chunk(entry_ids, READ_CHUNK):
    entries.update({e["id"]: e for e in await _read_entries(session, company_id, ledger_account, part)})
    if parsed.kind != "skattekonto":
      continue
    for linked_row in await skatteverket.fetch_rows_linked_to_entries(session, company_id, part):
      # A row of the staged pairs is not "already" linked, whatever it says.
      if linked_row["id"] not in rows:
        already_linked.setdefault(linked_row["journal_entry_id"], []).append(linked_row["amount"])

  details: list[PairPreview] = []
  for pair in described:
    pair_row_ids = list(dict.fromkeys(pair["external_ids"]))
    pair_entry_ids = list(dict.fromkeys(pair["journal_entry_ids"]))
    if any(i not in rows for i in pair_row_ids) or any(i not in entries for i in pair_entry_ids):
      return None
    outside = sorted((rows[i] for i in pair_row_ids), key=lambda r: (r["date"], r["id"]))
    currencies = {r["currency"] for r in outside}
    currency = outside[0]["currency"] if len(currencies) == 1 else None

    detail: PairPreview = {
      "rows": [_row_preview(r) for r in outside[:PAIR_PREVIEW_MAX_ROWS]],
      "row_count": len(outside),
      "rows_total": _sum_ore(r["amount"] for r in outside) if currency else None,
      "entries": [_entry_preview(entries[i], pair.get("allocations") or []) for i in pair_entry_ids],
    }
    if currency and currency != "SEK":
      detail["rows_currency"] = currency
    if len(pair_entry_ids) == 1:
      linked = already_linked.get(pair_entry_ids[0])
      if linked:
        detail["already_linked_count"] = len(linked)
        detail["already_linked_total"] = _sum_ore(linked)
      remainder = (remainders or {}).get(pair_entry_ids[0]) if parsed.kind == "skattekonto" else None
      if remainder is not None and Decimal(remainder).is_finite():
        detail["remainder_amount"] = remainder
    details.append(detail)

  return {"ledger_account": ledger_account, "pair_details": details, "pair_details_omitted": len(with_rows) - len(described)}
