"""Entries and an ordered trace for the reverse_entry tests of the reversal hooks (the recording Supabase clients of
reverse-entry-hooks-characterisation.test.ts, reverse-entry-migrated-deduction.test.ts and
reverse-entry-register-hooks.test.ts, on real Postgres).

A step of the trace is the call itself plus what the ledger holds at that moment, `<original>/<storno>` statuses, so
"after the CAS" or "before any write" reads from the row states instead of from the statements the engine happened to
send. The records the engine itself releases (the opening balance link, the depreciation row, the tax account row) all
name the entry; each shows up as a `release <table>` step before the first step that finds it let go.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

import pytest
from api.bookkeeping import engine, payment_sync
from api.closing import asset_component_reversal
from api.events.bus import event_bus
from api.expenses import claim_verifikat_reversal
from api.invoices import (
  collections_settlement_reversal,
  counterparty_setoff_reversal,
  customer_loss_reversal,
  invoice_verifikat_reversal,
  migrated_deduction_reversal,
  rot_rut_reclaim_reversal,
)
from api.salary import run_verifikat_reversal
from api.supplier_invoices import registration_reversal
from api.tests.bookkeeping.engine_fakes import _is_stub, fake_engine_owner_stubs, insert_accounts
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from api.transactions import service as banking
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

HOOKS: dict[str, Any] = {
  "sync_invoice_status_from_payment_entry": payment_sync,
  "sync_rot_rut_reclaim_after_reversal": rot_rut_reclaim_reversal,
  "assert_migrated_deduction_reversible": migrated_deduction_reversal,
  "sync_migrated_deduction_after_reversal": migrated_deduction_reversal,
  "assert_supplier_invoice_registration_reversible": registration_reversal,
  "release_supplier_invoice_registration_after_reversal": registration_reversal,
  "assert_invoice_verifikat_reversible": invoice_verifikat_reversal,
  "assert_salary_run_verifikat_reversible": run_verifikat_reversal,
  "assert_corrected_salary_run_verifikat_reversible": run_verifikat_reversal,
  "assert_expense_claim_verifikat_reversible": claim_verifikat_reversal,
}
"""The hook functions the TS file spies on, by the module api.common.composition.reversal_hooks calls them in."""

UNSPIED_HOOKS: tuple[tuple[Any, str], ...] = (
  (collections_settlement_reversal, "release_settlement_after_reversal"),
  (customer_loss_reversal, "assert_customer_loss_reversible"),
  (customer_loss_reversal, "sync_customer_loss_after_reversal"),
  (counterparty_setoff_reversal, "assert_counterparty_setoff_reversible"),
  (counterparty_setoff_reversal, "sync_counterparty_setoff_after_reversal"),
  (asset_component_reversal, "assert_component_replacement_reversible"),
  (asset_component_reversal, "assert_value_adjustment_reversible"),
  (asset_component_reversal, "release_components_after_reversal"),
)
"""The hooks the TS file leaves real, which find no row of their own: no-ops here only while their owner's PortStub."""

LINKS = {
  "fiscal_periods": ("opening_balance_entry_id", "opening_balances_set = true"),
  "depreciation_schedules": ("journal_entry_id", "posted_at IS NOT NULL"),
  "skattekonto_transactions": ("journal_entry_id", "true"),
}


async def replica(session: AsyncSession, sql: str, **params: Any) -> None:
  """One write with the triggers and foreign keys off: a row the test needs as it stands, however it came about."""
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(text(sql), params)
  await session.execute(text("SET LOCAL session_replication_role = origin"))


async def insert_entry(
  session: AsyncSession,
  s: Seeded,
  source_type: str,
  *,
  number: int = 7,
  source_id: str | None = None,
  status: str = "posted",
  correction_of_id: str | None = None,
  reverses_id: str | None = None,
  lines: tuple[tuple[str, int, int], ...] = (("1930", 100, 0), ("3001", 0, 100)),
) -> str:
  """A verifikat of `source_type` with its lines, as (account, debit, credit)."""
  entry_id = str(uuid4())
  await replica(
    session,
    """
      INSERT INTO journal_entries (id, company_id, user_id, fiscal_period_id, voucher_series, voucher_number, entry_date, description, source_type,
                                   source_id, status, correction_of_id, reverses_id, committed_at)
      VALUES (:id, :c, :u, :fp, 'A', :n, DATE '2026-03-10', 'Original', :st, :sid, :status, :co, :rev, now())
    """,
    id=entry_id,
    c=s.company_id,
    u=s.user_id,
    fp=s.fiscal_period_id,
    n=number,
    st=source_type,
    sid=source_id,
    status=status,
    co=correction_of_id,
    rev=reverses_id,
  )
  for order, (account, debit, credit) in enumerate(lines):
    await replica(
      session,
      """
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, line_description, sort_order)
        VALUES (:je, :a, :d, :k, 'Rad', :o)
      """,
      je=entry_id,
      a=account,
      d=debit,
      k=credit,
      o=order,
    )
  return entry_id


async def link_records(session: AsyncSession, s: Seeded, entry_id: str) -> None:
  """One record of each kind the engine itself releases, all naming the entry."""
  await replica(
    session, "UPDATE fiscal_periods SET opening_balance_entry_id = :je, opening_balances_set = true WHERE id = :fp", je=entry_id, fp=s.fiscal_period_id
  )
  asset_id = await scalar(
    session,
    """
      INSERT INTO assets (user_id, company_id, name, category, acquisition_date, acquisition_cost, useful_life_months, bas_asset_account,
                          bas_accumulated_account, bas_expense_account)
      VALUES (:u, :c, 'Dator', 'computer', '2025-09-01', 10000, 60, '1220', '1229', '7832') RETURNING id
    """,
    u=s.user_id,
    c=s.company_id,
  )
  await replica(
    session,
    """
      INSERT INTO depreciation_schedules (user_id, company_id, asset_id, fiscal_period_id, planned_depreciation, journal_entry_id, posted_at)
      VALUES (:u, :c, :a, :fp, 100, :je, now())
    """,
    a=asset_id,
    u=s.user_id,
    c=s.company_id,
    fp=s.fiscal_period_id,
    je=entry_id,
  )
  await replica(
    session,
    """
      INSERT INTO skattekonto_transactions (company_id, dedup_key, transaktionsdatum, transaktionstext, belopp_skatteverket, status, journal_entry_id)
      VALUES (:c, :k, DATE '2026-03-10', 'Slutlig skatt', 100, 'booked', :je)
    """,
    c=s.company_id,
    k=str(uuid4()),
    je=entry_id,
  )


@dataclass
class Reversal:
  """One verifikat under test, the trace of its storno, and the hooks' calls."""

  session: AsyncSession
  s: Seeded
  entry_id: str = ""
  trace: list[str] = field(default_factory=list)
  calls: dict[str, list[tuple[Any, ...]]] = field(default_factory=dict)
  fail_once: dict[str, Exception] = field(default_factory=dict)
  linked: set[str] = field(default_factory=set)

  async def state(self) -> str:
    original = await scalar(self.session, "SELECT status FROM journal_entries WHERE id = CAST(:id AS uuid)", id=self.entry_id)
    storno = await scalar(self.session, "SELECT status FROM journal_entries WHERE reverses_id = CAST(:id AS uuid)", id=self.entry_id)
    return f"{original}/{storno or '-'}"

  async def step(self, name: str) -> None:
    for table in sorted(self.linked):
      column, standing = LINKS[table]
      if not await scalar(self.session, f"SELECT count(*) FROM {table} WHERE {column} = CAST(:id AS uuid) AND {standing}", id=self.entry_id):
        self.linked.discard(table)
        self.trace.append(f"release {table}")
    self.trace.append(f"{name} [{await self.state()}]")

  async def run(self, entry_id: str, *, reversal_date: str | None = None, **options: Any) -> dict[str, Any]:
    """reverse_entry on the entry, from an empty trace."""
    self.entry_id = entry_id
    self.trace.clear()
    self.calls.clear()
    return await engine.reverse_entry(self.session, str(self.s.company_id), str(self.s.user_id), entry_id, reversal_date, **options)

  async def run_linked(self, entry_id: str, **options: Any) -> dict[str, Any]:
    await link_records(self.session, self.s, entry_id)
    self.linked = set(LINKS)
    return await self.run(entry_id, **options)

  def hook_calls(self) -> list[str]:
    return [name for step in self.trace if (name := step.split("(")[0]) in HOOKS]

  async def assert_nothing_written(self) -> None:
    """No storno, not even a cancelled one, and no voucher number drawn."""
    assert await self.state() == "posted/-"
    assert await scalar(self.session, "SELECT coalesce(sum(last_number), 0) FROM voucher_sequences WHERE company_id = :c", c=self.s.company_id) == 0


def describe(rec: Reversal, arg: Any) -> str:
  if arg is rec.session:
    return "<session>"
  if arg == str(rec.s.company_id):
    return "<company>"
  if arg == rec.entry_id:
    return "<entry>"
  if isinstance(arg, dict) and arg.get("id") == rec.entry_id and "lines" in arg:
    return "<original>"
  return repr(arg)


async def make_reversal(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, *, spy_hooks: bool) -> Reversal:
  """A company with a chart, and the trace on the emits and the bank-row release. With `spy_hooks` every hook function
  of HOOKS records its call instead of running; `fail_once` makes one raise."""
  fake_engine_owner_stubs(monkeypatch)
  s = await seed_company(session)
  await insert_accounts(session, s.company_id, s.user_id, "1510", "1513", "1930", "2440", "3001", "3002", "4010")
  rec = Reversal(session, s)

  async def emit(evt: Any, *, session: Any) -> None:
    del session
    await rec.step(f"emit {evt.type}")

  release = banking.release_reversed_entry_transactions

  async def traced_release(*args: Any, **kwargs: Any) -> Any:
    await rec.step("release_reversed_entry_transactions")
    return await release(*args, **kwargs)

  monkeypatch.setattr(event_bus, "emit", emit)
  monkeypatch.setattr(banking, "release_reversed_entry_transactions", traced_release)
  if spy_hooks:
    for name, module in HOOKS.items():
      monkeypatch.setattr(module, name, _spy(rec, name))
    for module, name in UNSPIED_HOOKS:
      if _is_stub(getattr(module, name)):
        monkeypatch.setattr(module, name, _no_op)
  return rec


def _spy(rec: Reversal, name: str) -> Callable[..., Any]:
  async def hook(*args: Any) -> None:
    rec.calls.setdefault(name, []).append(args)
    await rec.step(f"{name}({', '.join(describe(rec, a) for a in args)})")
    if name in rec.fail_once:
      raise rec.fail_once.pop(name)

  return hook


async def _no_op(*args: Any, **kwargs: Any) -> None:
  del args, kwargs
