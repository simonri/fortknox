"""Ledger-only settlements (account_reconciliation_settlements), read and written in one place, plus the one rule that
says when a settlement holds (port of src/lib/reconciliation/ledger-settlement-store.ts). Pure storage and that rule:
the policy is ledger_settlement.py, and nothing here imports the bank engine, which reads settlements itself.

A settlement is the statement "these verifikat explain each other on this account"; it never touches the ledger. The
rule lives in the reader: it is honoured only while every verifikat in it is still in the account's ledger-only list
and their open amounts still sum to zero. Otherwise its verifikat return to the list, flagged, with nothing to repair.

Accounted ran the writes on the caller's RLS client: only an owner, admin or member settles and undoes, each in their own
name, a settlement names the company's own verifikat only, and nobody deletes, so this store has no delete. The write
checks run against the session's acting user.
"""

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import service as bookkeeping
from api.common.logger import create_logger
from api.money import ORE_TOLERANCE, round_ore
from api.reconciliation import db

log = create_logger("reconciliation/ledger-settlement")

_RLS_MESSAGE = 'new row violates row-level security policy for table "account_reconciliation_settlements"'

type OpenAmounts = Mapping[str, Decimal | None]
"""Open amounts per verifikat as the bank engine computes them (open_amount_by_entry)."""


@dataclass(frozen=True)
class LedgerSettlementMember:
  settlement_id: str
  journal_entry_id: str
  # What the verifikat left open on the account when it was settled, debit positive.
  amount: Decimal
  settled_by: str
  settled_at: str


@dataclass(frozen=True)
class SettledLedgerEntry:
  member: LedgerSettlementMember
  # The verifikat's open amount on the account now, debit positive.
  amount: Decimal
  # Another verifikat of the settlement is dated outside the reader's window: the reader carries this one on its own
  # bridge line instead of dropping it silently.
  outside_window: bool


@dataclass
class ResolvedLedgerSettlements:
  # In-window verifikat a settlement that still holds explains: they leave the ledger-only list.
  settled: dict[str, SettledLedgerEntry] = field(default_factory=dict)
  # In-window verifikat whose settlement no longer holds: they stay in the list, flagged.
  broken: dict[str, LedgerSettlementMember] = field(default_factory=dict)
  # Every row of the settlements above, by settlement id.
  groups: dict[str, list[LedgerSettlementMember]] = field(default_factory=dict)


async def fetch_live_ledger_settlements(session: AsyncSession, company_id: Any, account_number: str) -> list[LedgerSettlementMember]:
  """fetchLiveLedgerSettlements: every live (not undone) settlement row on one ledger account. Raises on a failed read."""
  try:
    async with session.begin_nested():
      found = await db.rows(
        session,
        """
        SELECT settlement_id, journal_entry_id, amount, settled_by, settled_at FROM account_reconciliation_settlements
         WHERE company_id = CAST(:c AS uuid) AND account_number = :acct AND undone_at IS NULL
        """,
        {"c": str(company_id), "acct": account_number},
      )
  except Exception as err:
    raise RuntimeError(f"Kunde inte läsa kopplade verifikat: {err}") from err
  return [LedgerSettlementMember(r["settlement_id"], r["journal_entry_id"], round_ore(db.num(r["amount"])), r["settled_by"], r["settled_at"]) for r in found]


@dataclass(frozen=True)
class SettlementInsert:
  ok: bool
  # The partial unique index: one of the verifikat was settled in between.
  duplicate: bool = False
  message: str = ""


async def insert_ledger_settlement(
  session: AsyncSession, company_id: Any, *, settlement_id: str, account_number: str, settled_by: Any, entries: Sequence[Mapping[str, Any]]
) -> SettlementInsert:
  """insertLedgerSettlement: one statement, so the settlement lands whole or not at all. `entries` are
  {journal_entry_id, amount}. A settlement is always named verifikat by verifikat (no matcher proposes one). The INSERT
  policy refuses a viewer, a non-member, a settlement in someone else's name and another company's verifikat."""
  [policy] = await db.rows(
    session,
    f"""
    SELECT app.current_user_id() IS NULL
      OR (CAST(:u AS uuid) = app.current_user_id()
          AND CAST(:c AS uuid) IN ({db.WRITER_COMPANIES})
          AND NOT EXISTS (
            SELECT 1 FROM unnest(CAST(:jes AS uuid[])) AS x(je)
             WHERE NOT EXISTS (SELECT 1 FROM journal_entries je WHERE je.id = x.je AND je.company_id = CAST(:c AS uuid)))) AS allowed
    """,
    {"c": str(company_id), "u": str(settled_by), "jes": [e["journal_entry_id"] for e in entries]},
  )
  if not policy["allowed"]:
    return SettlementInsert(False, message=_RLS_MESSAGE)
  basis = bookkeeping.link_basis_columns("user_confirmed")
  _, error = await db.attempt(
    session,
    lambda: db.execute(
      session,
      """
      INSERT INTO account_reconciliation_settlements
        (company_id, settlement_id, account_number, journal_entry_id, amount, settled_by, link_basis, link_evidence)
      SELECT CAST(:c AS uuid), CAST(:sid AS uuid), :acct, x.je, x.amount, CAST(:u AS uuid), :basis, CAST(:evidence AS jsonb)
        FROM unnest(CAST(:jes AS uuid[]), CAST(:amounts AS numeric[])) WITH ORDINALITY AS x(je, amount, n) ORDER BY x.n
      """,
      {
        "c": str(company_id),
        "sid": settlement_id,
        "acct": account_number,
        "u": str(settled_by),
        "basis": basis["link_basis"],
        "evidence": None if basis["link_evidence"] is None else json.dumps(basis["link_evidence"]),
        "jes": [e["journal_entry_id"] for e in entries],
        "amounts": [e["amount"] for e in entries],
      },
    ),
  )
  if error is None:
    return SettlementInsert(True)
  duplicate = getattr(error.orig, "sqlstate", None) == "23505" or "ux_account_reconciliation_settlements_active" in str(error.orig)
  return SettlementInsert(False, duplicate, str(error.orig))


async def stamp_ledger_settlement_undone(session: AsyncSession, company_id: Any, account_number: str, settlement_id: str, undone_by: Any) -> list[str]:
  """stampLedgerSettlementUndone: stamp a settlement as undone (never deleted) and answer its verifikat. The guard on
  undone_at makes it race-safe; an id that is no live settlement on this account answers [], as does one the UPDATE policy
  hides from the caller (a viewer, a non-member). Undoing in someone else's name raises."""

  async def stamp() -> list[dict[str, Any]]:
    stamped = await db.rows(
      session,
      f"""
      UPDATE account_reconciliation_settlements SET undone_at = now(), undone_by = CAST(:u AS uuid)
       WHERE company_id = CAST(:c AS uuid) AND account_number = :acct AND settlement_id = CAST(:sid AS uuid) AND undone_at IS NULL
         AND (app.current_user_id() IS NULL OR company_id IN ({db.WRITER_COMPANIES}))
      RETURNING journal_entry_id, app.current_user_id() IS NULL OR undone_by = app.current_user_id() AS allowed
      """,
      {"u": str(undone_by), "c": str(company_id), "acct": account_number, "sid": settlement_id},
    )
    if not all(r["allowed"] for r in stamped):
      raise RuntimeError(f"Kunde inte koppla bort verifikaten: {_RLS_MESSAGE}")
    return stamped

  found, error = await db.attempt(session, stamp)
  if error:
    raise RuntimeError(f"Kunde inte koppla bort verifikaten: {error}") from error
  return [r["journal_entry_id"] for r in found or []]


def _holds(members: list[LedgerSettlementMember], open_: OpenAmounts) -> bool:
  """Every verifikat is in the set with an amount, and the amounts sum to zero to the öre."""
  total = Decimal(0)
  for m in members:
    amount = open_.get(m.journal_entry_id)
    if amount is None:
      return False
    total += amount
  return len(members) >= 2 and abs(round_ore(total)) < ORE_TOLERANCE


async def resolve_ledger_settlements(
  session: AsyncSession,
  company_id: Any,
  account_number: str,
  window_open: OpenAmounts,
  fetch_span_open: Callable[[str, str], Awaitable[OpenAmounts]],
  pre_read: list[LedgerSettlementMember] | None = None,
) -> ResolvedLedgerSettlements:
  """resolveLedgerSettlements: sort the reader's ledger-only verifikat (`window_open`) into settled and not. A settlement
  with a verifikat outside the window is judged on `fetch_span_open(from, to)`, the same list over the dates it spans.
  A failed read resolves to nothing settled: every verifikat stays listed, which the bridge already accounts for."""
  if not window_open:
    return ResolvedLedgerSettlements()
  try:
    live = pre_read if pre_read is not None else await fetch_live_ledger_settlements(session, company_id, account_number)
    groups: dict[str, list[LedgerSettlementMember]] = {}
    for m in live:
      groups.setdefault(m.settlement_id, []).append(m)
    # Only settlements with a verifikat in this window concern this reader.
    groups = {sid: members for sid, members in groups.items() if any(m.journal_entry_id in window_open for m in members)}
    if not groups:
      return ResolvedLedgerSettlements()

    span_open: OpenAmounts = {}
    cut_ids = list(
      dict.fromkeys(m.journal_entry_id for members in groups.values() if any(x.journal_entry_id not in window_open for x in members) for m in members)
    )
    if cut_ids:
      async with session.begin_nested():
        found = await db.rows(
          session,
          "SELECT entry_date FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) ORDER BY entry_date",
          {"c": str(company_id), "ids": cut_ids},
        )
      if found:
        span_open = await fetch_span_open(found[0]["entry_date"], found[-1]["entry_date"])

    resolved = ResolvedLedgerSettlements(groups=groups)
    for members in groups.values():
      whole = all(m.journal_entry_id in window_open for m in members)
      ok = _holds(members, window_open if whole else span_open)
      for m in members:
        if m.journal_entry_id not in window_open:
          continue
        amount = window_open[m.journal_entry_id]
        if ok and amount is not None:
          resolved.settled[m.journal_entry_id] = SettledLedgerEntry(m, amount, outside_window=not whole)
        else:
          resolved.broken[m.journal_entry_id] = m
    return resolved
  except Exception as err:
    log.warn("ledger settlement read failed; every verifikat stays listed", {"companyId": str(company_id), "accountNumber": account_number, "error": str(err)})
    return ResolvedLedgerSettlements()
