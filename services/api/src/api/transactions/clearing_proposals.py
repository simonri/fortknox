"""Clearing proposals (port of src/lib/transactions/clearing-proposals.ts, banking.api.18, ported early by banking.delta.15):
the plug-in point through which a block that books money onto a clearing account says which bank row is that money arriving.

The till's day voucher debits card and Swish to 1686; the acquirer's payout and every Swish payment then reach the bank as
ordinary rows, and a row booked as sales a second time doubles the revenue. A proposer that recognises such a row proposes
booking it against the clearing account.

The bank side owns which rows may be offered at all (incoming, open, no stronger match: an invoice, a supplier invoice, a
ROT/RUT payout, an existing verifikat, a transfer between the company's own accounts) and which rows are already booked
against an account; the proposer owns what its own records say. The list propose_for_transactions runs is
api.common.composition.clearing_proposals.

Proposals only: nothing here books, and books_without_review never books a clearing proposal from the row
(api.transactions.direct_booking). The proposers depend on this file's types only.
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, TypedDict

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.common.zod import js_trim
from api.money import to_double


class ClearingBankRow(TypedDict):
  """A bank row as a proposer sees it. `amount` is positive: only incoming rows are offered. `text` is the bank's own text
  when the row kept it, else the working title."""

  id: str
  date: str
  amount: Any
  currency: str | None
  text: str
  merchant_name: str | None
  transaction_method: str | None


@dataclass(frozen=True, slots=True)
class ClearingProposer:
  id: str
  """Stable, kebab-case: the log line names it."""
  module: str
  """The lib/modules id of the block that owns it (Accounted's module ids, verbatim)."""
  propose: Callable[..., Awaitable[Any]]
  """propose(session, company_id, asked, bank) -> at most one proposal per asked row, keyed by transaction id. May raise: the
  other proposals go on without it. Reads nothing for a company it has no records for beyond the one query that tells."""


_STRONGER_MATCHES = (
  "invoice_id",
  "supplier_invoice_id",
  "potential_invoice_id",
  "potential_supplier_invoice_id",
  "potential_rot_rut_payout_request_id",
  "potential_journal_entry_id",
)

_COLUMNS = ", ".join(
  f"t.{column}"
  for column in (
    "id",
    "date",
    "amount",
    "currency",
    "description",
    "original_description",
    "merchant_name",
    "transaction_method",
    "counterparty_iban",
    "journal_entry_id",
    "is_ignored",
    "is_business",
    *_STRONGER_MATCHES,
  )
)


def clearing_candidate(tx: Mapping[str, Any]) -> bool:
  """clearingCandidate: whether a row may be offered as a clearing, from the row alone: money in, not booked, not ignored,
  not marked private, and no stronger match already on it. A transfer between the company's own accounts needs the cash
  accounts and is checked by the runner."""
  if not to_double(tx["amount"]) > 0:
    return False
  if tx.get("journal_entry_id") or tx.get("is_ignored") or tx.get("is_business") is False:
    return False
  return not any(tx.get(column) for column in _STRONGER_MATCHES)


def _bank_row(tx: Mapping[str, Any]) -> ClearingBankRow:
  original = tx.get("original_description")
  words = original if original is not None else tx.get("description")
  return {
    "id": str(tx["id"]),
    "date": str(tx["date"]),
    "amount": tx["amount"],
    "currency": tx.get("currency"),
    "text": js_trim(words or ""),
    "merchant_name": tx.get("merchant_name"),
    "transaction_method": tx.get("transaction_method"),
  }


def _normalize_iban(iban: str | None) -> str:
  return "".join((iban or "").split()).upper()


# How far past the window a verifikat that clears it may be dated: a samlingsverifikat for a month's Swish rows is often
# dated the month's last day.
_CLEARED_ENTRY_SLACK_DAYS = 31


class ClearingBankRows:
  """clearingBankRows: the bank rows a proposer may ask for beyond the ones it is asked about, for one company and one run."""

  def __init__(self, session: AsyncSession, company_id: Any) -> None:
    self._session = session
    self._company_id = company_id
    self._own_ibans: frozenset[str] | None = None

  async def _rows(self, sql: str, **params: Any) -> list[dict[str, Any]]:
    async with self._session.begin_nested():
      return [pg_row(r) for r in (await self._session.execute(text(sql), {"c": self._company_id, **params})).mappings().all()]

  async def own_ibans(self) -> frozenset[str]:
    """The company's own IBANs, read once per run and only when a row names a counterparty IBAN."""
    if self._own_ibans is None:
      rows = await self._rows("SELECT iban FROM cash_accounts WHERE company_id = :c")
      self._own_ibans = frozenset(iban for r in rows if (iban := _normalize_iban(r["iban"])))
    return self._own_ibans

  async def open(self, from_: str, to: str) -> list[ClearingBankRow]:
    """The rows dated from..to (inclusive) that may be offered as a clearing: the same definition as the asked rows, so a
    proposer can see what competes with them."""
    rows = await self._rows(
      f"""
      SELECT {_COLUMNS} FROM unbooked_bank_rows t
      WHERE t.company_id = :c AND t.amount > 0 AND t.is_ignored = false
        AND t.date >= CAST(CAST(:from AS text) AS date) AND t.date <= CAST(CAST(:to AS text) AS date)
      ORDER BY t.id
      """,
      **{"from": from_, "to": to},
    )
    candidates = [r for r in rows if clearing_candidate(r)]
    if any(_normalize_iban(r["counterparty_iban"]) for r in candidates):
      own = await self.own_ibans()
      candidates = [r for r in candidates if _normalize_iban(r["counterparty_iban"]) not in own]
    return [_bank_row(r) for r in candidates]

  async def cleared(self, accounts: Sequence[str], from_: str, to: str) -> list[ClearingBankRow]:
    """The incoming rows dated from..to that are booked against one of `accounts` (a posted verifikat crediting it, through
    the row's pointer or its bank-line link), each once. One statement for the TS's chunked reads of the same rows."""
    if not accounts:
      return []
    entries_to = date.fromisoformat(to) + timedelta(days=_CLEARED_ENTRY_SLACK_DAYS)
    rows = await self._rows(
      f"""
      WITH crediting AS (
        SELECT DISTINCT e.id FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id
        WHERE e.company_id = :c AND e.status = 'posted'
          AND e.entry_date >= CAST(CAST(:from AS text) AS date) AND e.entry_date <= :entries_to
          AND l.account_number = ANY(:accounts) AND l.credit_amount > 0
      )
      SELECT {_COLUMNS} FROM transactions t
      WHERE t.company_id = :c AND t.amount > 0
        AND t.date >= CAST(CAST(:from AS text) AS date) AND t.date <= CAST(CAST(:to AS text) AS date)
        AND (t.journal_entry_id IN (SELECT id FROM crediting)
          OR EXISTS (
            SELECT 1 FROM transaction_voucher_links k
            WHERE k.company_id = :c AND k.transaction_id = t.id AND k.role = 'bank_line' AND k.journal_entry_id IN (SELECT id FROM crediting)
          ))
      ORDER BY t.id
      """,
      **{"from": from_, "to": to, "entries_to": entries_to, "accounts": list(accounts)},
    )
    return [_bank_row(r) for r in rows]


async def propose_clearings(
  session: AsyncSession, company_id: Any, transactions: Sequence[Mapping[str, Any]], proposers: Sequence[ClearingProposer], log: Any = None
) -> dict[str, dict[str, Any]]:
  """proposeClearings: every proposer's answer for the rows that may be offered a clearing, keyed by transaction id; the
  first proposer in the list wins a row two answer for. A proposer that raises is logged and skipped. A row that turns out
  to be a transfer between the company's own accounts is dropped."""
  out: dict[str, dict[str, Any]] = {}
  candidates = [tx for tx in transactions if clearing_candidate(tx)]
  if not candidates or not proposers:
    return out

  bank = ClearingBankRows(session, company_id)
  asked = [_bank_row(tx) for tx in candidates]
  for proposer in proposers:
    try:
      async with session.begin_nested():
        answer: Mapping[str, dict[str, Any]] = await proposer.propose(session, company_id, asked, bank)
    except Exception as err:
      if log is not None:
        log.warning("clearing proposer failed; the other proposals stand", proposer=proposer.id, error=str(err))
      continue
    for tx_id, proposal in answer.items():
      out.setdefault(str(tx_id), proposal)
  if not out:
    return out

  named = [tx for tx in candidates if str(tx["id"]) in out and _normalize_iban(tx.get("counterparty_iban"))]
  if named:
    try:
      own = await bank.own_ibans()
    except Exception as err:
      # Unsure whether they are transfers: offer them nothing.
      for tx in named:
        del out[str(tx["id"])]
      if log is not None:
        log.warning("own accounts read failed; clearing proposals withheld from rows naming an IBAN", error=str(err))
    else:
      for tx in named:
        if _normalize_iban(tx.get("counterparty_iban")) in own:
          del out[str(tx["id"])]
  return out
