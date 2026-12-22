"""TS bodies of the other modules' helpers the reconciliation ports call while those are PortStubs (banking's is-booked,
link-journal-entry and cash-accounts siblings, invoicing's match-log, skatteverket's imported storno pairs). A test
installs them with `install_fakes` (or monkeypatches the one it needs); the owners replace the stubs with their ports and
these go away."""

import math
import re
from datetime import date, timedelta
from typing import Any

import pytest
from api.cash_accounts import service as cash_accounts
from api.invoices import service as invoicing
from api.reconciliation import db
from api.transactions import service as transactions_service


def normalize_iban(iban: str | None) -> str | None:
  """cash-accounts/ledger-slots.ts normalizeIban."""
  if not iban:
    return None
  normalized = re.sub(r"\s+", "", iban).upper()
  return normalized or None


def should_repoint_to_sibling(described: dict[str, Any], sibling: dict[str, Any]) -> bool:
  """cash-accounts/service.ts shouldRepointToSibling."""
  if sibling["live"]:
    return True
  if not described["own"]["released"]:
    return False
  return not any(row["live"] for row in described["siblings"])


def has_bank_line_junction_row(rows: list[dict[str, Any]] | None) -> bool:
  """transactions/is-booked.ts hasBankLineJunctionRow."""
  if not isinstance(rows, list):
    return False
  return any((row.get("role") or "bank_line") == "bank_line" for row in rows)


async def has_live_journal_entry_link(session: Any, company_id: Any, journal_entry_id: Any) -> bool:
  """transactions/link-journal-entry.ts hasLiveJournalEntryLink."""
  if not journal_entry_id:
    return False
  row = await db.one(
    session,
    "SELECT status FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": str(journal_entry_id), "c": str(company_id)},
  )
  return bool(row and row.get("status") == "posted")


class MatchLog:
  """invoices/match-log.ts logMatchEvent, recording each call (the TS tests asserted on the payment_match_log insert)."""

  def __init__(self) -> None:
    self.calls: list[tuple[Any, str, str, dict[str, Any]]] = []

  async def __call__(self, session: Any, user_id: Any, transaction_id: Any, action: str, opts: dict[str, Any] | None = None) -> None:
    self.calls.append((user_id, str(transaction_id), action, dict(opts or {})))


def install_fakes(monkeypatch: pytest.MonkeyPatch, *, siblings: dict[str, Any] | None = None) -> MatchLog:
  """The stubbed helpers with their TS bodies. describeCashAccountSiblings answers `siblings` (the TS's result for the
  scenario: None, or `{own, siblings}`)."""
  log = MatchLog()
  monkeypatch.setattr(invoicing, "log_match_event", log)
  monkeypatch.setattr(transactions_service, "has_bank_line_junction_row", has_bank_line_junction_row)
  monkeypatch.setattr(transactions_service, "has_live_journal_entry_link", has_live_journal_entry_link)
  monkeypatch.setattr(cash_accounts, "normalize_iban", normalize_iban)
  monkeypatch.setattr(cash_accounts, "should_repoint_to_sibling", should_repoint_to_sibling)

  async def describe(session: Any, company_id: Any, cash_account_id: str) -> dict[str, Any] | None:
    return siblings

  monkeypatch.setattr(cash_accounts, "describe_cash_account_siblings", describe)
  return log


# skatteverket/skattekonto-cancelled-entries.ts: loadImportedStornoPairs (skatteverket's stub) and the pure
# findImportedStornoPairs it runs, with their TS bodies.

CANCELLATION_LOOKAROUND_DAYS = 31


def _js_math_round(v: float) -> int:
  return math.floor(v + 0.5)


def _signature(entry: dict[str, Any], negate: bool) -> str:
  net: dict[str, int] = {}
  for line in entry["lines"]:
    ore = _js_math_round(float(line.get("debit_amount") or 0) * 100) - _js_math_round(float(line.get("credit_amount") or 0) * 100)
    net[line["account_number"]] = net.get(line["account_number"], 0) + ore
  return "|".join(f"{acc}:{-v if negate else v}" for acc, v in sorted(net.items()) if v != 0)


def _names_voucher(text: str | None, entry: dict[str, Any]) -> bool:
  if not text or entry.get("voucher_number") is None:
    return False
  ref = f"{entry.get('voucher_series') or ''}{entry['voucher_number']}"
  return re.search(rf"(^|[^0-9A-Za-z]){re.escape(ref)}($|[^0-9A-Za-z])", text, re.IGNORECASE) is not None


def _anchored(a: dict[str, Any], b: dict[str, Any]) -> bool:
  return a["entry_date"] == b["entry_date"] or _names_voucher(b.get("description"), a) or _names_voucher(a.get("description"), b)


def _is_linked_storno(e: dict[str, Any]) -> bool:
  return e["status"] == "reversed" or bool(e.get("reverses_id")) or bool(e.get("reversed_by_id"))


def find_imported_storno_pairs(entries: list[dict[str, Any]]) -> list[tuple[str, str]]:
  """findImportedStornoPairs: content-mirrored posted entries anchored by date or a voucher reference, one to one, in
  date then voucher order."""
  open_ = sorted(
    (e for e in entries if e["status"] == "posted" and not _is_linked_storno(e)),
    key=lambda e: (e["entry_date"], e.get("voucher_number") or 0, e["id"]),
  )
  sig = {e["id"]: _signature(e, False) for e in open_}
  neg = {e["id"]: _signature(e, True) for e in open_}
  paired: set[str] = set()
  pairs: list[tuple[str, str]] = []
  for i, a in enumerate(open_):
    if a["id"] in paired or not sig[a["id"]]:
      continue
    for b in open_[i + 1 :]:
      if b["id"] in paired or sig[b["id"]] != neg[a["id"]] or not _anchored(a, b):
        continue
      paired.update((a["id"], b["id"]))
      pairs.append((a["id"], b["id"]))
      break
  return pairs


async def load_imported_storno_pairs(session: Any, company_id: Any, from_: str, to: str, account: str = "1630") -> list[tuple[str, str]]:
  """loadImportedStornoPairs: the pairs among the entries touching `account` in [from_ - 31 days, to + 31 days], each read
  with all its lines."""
  heads = await db.rows(
    session,
    """
    SELECT DISTINCT je.id, je.entry_date, je.status, je.voucher_series, je.voucher_number, je.description, je.reverses_id, je.reversed_by_id
      FROM journal_entries je JOIN journal_entry_lines l ON l.journal_entry_id = je.id
     WHERE je.company_id = CAST(:c AS uuid) AND l.account_number = :acct
       AND je.entry_date >= :f AND je.entry_date <= :t
    """,
    {
      "c": str(company_id),
      "acct": account,
      "f": date.fromisoformat(from_) - timedelta(days=CANCELLATION_LOOKAROUND_DAYS),
      "t": date.fromisoformat(to) + timedelta(days=CANCELLATION_LOOKAROUND_DAYS),
    },
  )
  if not heads:
    return []
  by_id = {h["id"]: {**h, "lines": []} for h in heads}
  lines = await db.rows(
    session,
    """
    SELECT journal_entry_id, account_number, debit_amount, credit_amount FROM journal_entry_lines
     WHERE journal_entry_id = ANY(CAST(:ids AS uuid[])) ORDER BY id
    """,
    {"ids": list(by_id)},
  )
  for line in lines:
    by_id[line["journal_entry_id"]]["lines"].append(line)
  return find_imported_storno_pairs(list(by_id.values()))
