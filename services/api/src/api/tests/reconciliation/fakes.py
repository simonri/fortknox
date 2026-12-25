"""TS bodies of the other modules' helpers the reconciliation ports call while those are PortStubs (banking's is-booked,
link-journal-entry and cash-accounts siblings, invoicing's match-log). A test
installs them with `install_fakes` (or monkeypatches the one it needs); the owners replace the stubs with their ports and
these go away."""

import re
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
