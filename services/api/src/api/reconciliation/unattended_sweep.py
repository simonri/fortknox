"""The unattended per-account reconciliation sweep (port of src/lib/reconciliation/unattended-sweep.ts, ported early by
reconciliation.api.01): one runReconciliation per enabled cash account, at the unattended floor, persisting the
0.75-0.89 band as suggestions. What the post-sync path and "Kör matchning igen" (bank/run all_accounts) run."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import db
from api.reconciliation.cash_account_scope import DEFAULT_SETTLEMENT_ACCOUNT

log = create_logger("reconciliation.unattended-sweep")


@dataclass
class SweepAccountResult:
  cash_account_id: str | None
  account_number: str
  currency: str
  applied: int = 0
  errors: int = 0
  skipped_below_threshold: int = 0
  suggested: int = 0
  candidates: int = 0
  proposed: int = 0


@dataclass
class UnattendedSweepResult:
  accounts: list[SweepAccountResult] = field(default_factory=list)
  applied: int = 0
  errors: int = 0
  skipped_below_threshold: int = 0
  suggested: int = 0
  unmatched: int = 0


def to_sweep_summary(result: UnattendedSweepResult, *, date_from: str | None = None, date_to: str | None = None) -> dict[str, Any]:
  """toSweepSummary: the SIE import's persisted sweep summary."""
  now = datetime.now(UTC)
  return {
    "auto_linked": result.applied,
    "suggested": result.suggested,
    "unmatched": result.unmatched,
    "errors": result.errors,
    "date_from": date_from,
    "date_to": date_to,
    "ran_at": now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z",
  }


async def run_unattended_reconciliation_sweep(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  *,
  date_from: str | None = None,
  date_to: str | None = None,
  confidence_threshold: float | None = None,
  persist_suggestions: bool = True,
  ledger_accounts: Sequence[str] | None = None,
  journal_entry_ids: Sequence[str] | None = None,
) -> UnattendedSweepResult:
  """runUnattendedReconciliationSweep: every enabled cash account in ledger order (1930/SEK when the company has none),
  each scoped to its own id; the primary alone claims unassigned rows. A failed account counts one error and the
  sweep goes on (its writes roll back with its savepoint).

  `ledger_accounts` sweeps only those ledger accounts' cash accounts (a bank sync sweeps the accounts it fetched); one
  without an enabled row is skipped, never widened to the pooled 1930 run. `journal_entry_ids` keeps only these
  verifikat's matches (run_reconciliation's only_journal_entry_ids): the sweep a door runs for the one verifikat it
  just posted."""
  floor = confidence_threshold if confidence_threshold is not None else bank.DEFAULT_UNATTENDED_CONFIDENCE_THRESHOLD
  try:
    rows = await db.rows(
      session,
      "SELECT id, ledger_account, currency, is_primary FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND enabled = true ORDER BY ledger_account",
      {"c": str(company_id)},
    )
  except Exception as err:
    raise RuntimeError("Kunde inte hämta kassakonton för avstämningssvepet") from err

  scoped = rows if ledger_accounts is None else [row for row in rows if row["ledger_account"] in set(ledger_accounts)]
  scopes: list[tuple[str | None, str, str, bool]] = (
    [(row["id"], row["ledger_account"], row.get("currency") or "SEK", bool(row.get("is_primary"))) for row in scoped]
    if scoped or ledger_accounts is not None
    else [(None, DEFAULT_SETTLEMENT_ACCOUNT, "SEK", True)]
  )
  named: dict[str, Any] = {} if journal_entry_ids is None else {"only_journal_entry_ids": journal_entry_ids}

  accounts: list[SweepAccountResult] = []
  for cash_account_id, account_number, currency, include_unassigned in scopes:
    try:
      async with session.begin_nested():
        result = await bank.run_reconciliation(
          session,
          company_id,
          user_id,
          date_from=date_from,
          date_to=date_to,
          account_number=account_number,
          currency=currency,
          cash_account_id=cash_account_id,
          include_unassigned=include_unassigned,
          confidence_threshold=floor,
          persist_suggestions=persist_suggestions,
          **named,
        )
      accounts.append(
        SweepAccountResult(
          cash_account_id,
          account_number,
          currency,
          applied=result.applied,
          errors=result.errors,
          skipped_below_threshold=result.skipped_below_threshold,
          suggested=result.suggested,
          candidates=result.candidates,
          proposed=len(result.matches),
        )
      )
    except Exception as err:
      log.warn(
        "per-account sweep run failed; continuing with remaining accounts",
        {
          "companyId": str(company_id),
          "entityType": "cash_account",
          "details": {"accountNumber": account_number, "cashAccountId": cash_account_id, "message": str(err)},
        },
      )
      accounts.append(SweepAccountResult(cash_account_id, account_number, currency, errors=1))

  applied = sum(a.applied for a in accounts)
  suggested = sum(a.suggested for a in accounts)
  candidates = sum(a.candidates for a in accounts)
  return UnattendedSweepResult(
    accounts=accounts,
    applied=applied,
    errors=sum(a.errors for a in accounts),
    skipped_below_threshold=sum(a.skipped_below_threshold for a in accounts),
    suggested=suggested,
    unmatched=max(0, candidates - applied - suggested),
  )
