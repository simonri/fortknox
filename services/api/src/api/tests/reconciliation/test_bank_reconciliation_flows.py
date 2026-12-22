"""src/lib/reconciliation/__tests__/bank-reconciliation.test.ts, part 2: the database-backed suites (runReconciliation,
the candidate lists, manualLink, its room on the verifikat's bank leg, linkTransactionToVouchers, unlinkReconciliation,
getReconciliationStatus, the unscoped cash-account diagnostic). Part 1 (the pure functions) is
test_bank_reconciliation.py.

Accounted queued each PostgREST answer; here every scenario is real rows: verifikat with their bank lines (reversed,
storno and correction chains built as correctEntry leaves them), transactions, cash accounts and junction anchors. The
status cases answered get_bank_reconciliation_facts with a canned object there; here they are the rows it reads.
Where the TS asserted builder calls (an update payload, an `is` filter, an insert's rows), the test asserts the row
state the call produced. The other modules' stubbed helpers run their TS bodies (fakes.install_fakes); the #1643
sibling scans answer the {own, siblings} describeCashAccountSiblings computes from the TS fixture's rows and
connection statuses.

The suite is at f55bc8614. bank-reconciliation.ts itself is reconciliation.delta.04's, so the cases that need it at the
pin are behind_pin (strict: they turn required when it closes). They name what that port will have: run_reconciliation's
only_journal_entry_ids, manual_link's bank_leg_overrun, and link learning's learn_from_bank_link /
learn_from_bank_links(session, company_id, link or links, evidence) called through api.transactions.link_learning
(banking.api.19).

The status cases marked MOVED UPSTREAM left the TS suite at the pin for tests/pg/bank-reconciliation-facts.pg.test.ts;
they stay here until that suite is ported. fetchJunctionLinkMap is gone at the pin; its tests go with the function.

Three kinds of TS fixture the database cannot hold are produced at the read instead:
- a concurrent writer between the read and the optimistic-lock write (`ConcurrentWriter`: a real UPDATE that links
  the row just before the guarded statement runs);
- a failing statement (`failing_statements`, `failing_writes`, `fail_attempt`: a real database error);
- an ignored row that still carries a journal_entry_id, and duplicate junction rows (`patch_rows`: the read's answer),
  which transactions_is_ignored_no_journal_entry and transaction_voucher_links_tx_je_unique forbid.
"""

from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from importlib import import_module
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.db_error import error_cause_tag
from api.events.bus import event_bus
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import candidates, db
from api.reconciliation.limits import MAX_BANK_ROW_SPLIT
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.port_manifest import behind_pin
from api.tests.reconciliation.conftest import Recorder
from api.tests.reconciliation.fakes import MatchLog, install_fakes
from api.tests.reconciliation.rows import (
  L,
  bank_lines,
  cash_account,
  entry,
  failing_statements,
  fiscal_year,
  invoice,
  junction,
  raise_db_error,
  reverse,
  transaction,
  tx_row,
)
from api.transactions import inbox_underlag
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

D = date(2026, 6, 15)

AT_PIN = behind_pin("files", "src/lib/reconciliation/bank-reconciliation.ts", "the bank engine at the pin")

TIMEOUT = "canceling statement due to statement timeout"


@pytest.fixture
def match_log(monkeypatch: pytest.MonkeyPatch) -> MatchLog:
  return install_fakes(monkeypatch)


class Learner:
  """lib/transactions/link-learning.ts (crm#1746), spied on: the learner has its own tests; here which evidence each
  door hands it, and that the link stands whatever it answers."""

  def __init__(self) -> None:
    self.one = Recorder({"outcome": "learned"})
    self.many = Recorder()


@pytest.fixture(autouse=True)
def learner(monkeypatch: pytest.MonkeyPatch) -> Learner:
  spy = Learner()
  try:
    module = import_module("api.transactions.link_learning")
  except ModuleNotFoundError:
    return spy  # behind the pin: the cases that expect a call are AT_PIN
  monkeypatch.setattr(module, "learn_from_bank_link", spy.one, raising=False)
  monkeypatch.setattr(module, "learn_from_bank_links", spy.many, raising=False)
  return spy


async def failing_writes(session: AsyncSession, table: str, when: str, message: str, code: str) -> None:
  """From here on `table` refuses the write `when` ('BEFORE INSERT', 'BEFORE UPDATE OF ...') with `message` and `code`,
  as a guard trigger does; rolled back with the test."""
  await session.execute(
    text(f"CREATE FUNCTION pg_temp.refuse_write() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION '{message}' USING ERRCODE = '{code}'; END $$")
  )
  await session.execute(text(f"CREATE TRIGGER aaa_refuse_write {when} ON {table} FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse_write()"))


async def voucher(session: AsyncSession, s: Seeded, number: int, amount: Any, on: date = D, account: str = "1930", **kwargs: Any) -> UUID:
  """A posted verifikat moving `amount` on the bank account (+ in, - out)."""
  return await entry(session, s, number, bank_lines(amount, account), on=on, **kwargs)


async def links_of(session: AsyncSession, tx: UUID) -> list[tuple[str, Decimal, str]]:
  found = await session.execute(
    text("SELECT journal_entry_id, allocated_amount, role FROM transaction_voucher_links WHERE transaction_id = :t ORDER BY allocated_amount"), {"t": tx}
  )
  return [(str(r[0]), r[1], r[2]) for r in found]


class ConcurrentWriter:
  """Another session links the transaction between our read and the guarded write: right before the `nth` db.attempt
  (0-based) runs, the row is linked to `entry_id`."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch, transaction_id: UUID, entry_id: UUID, nth: int = 0) -> None:
    self.calls = 0
    real = db.attempt

    async def attempt(session: AsyncSession, run: Callable[[], Awaitable[Any]]) -> Any:
      if self.calls == nth:
        await session.execute(
          text("UPDATE transactions SET journal_entry_id = :je, reconciliation_method = 'manual' WHERE id = :t"), {"je": entry_id, "t": transaction_id}
        )
      self.calls += 1
      return await real(session, run)

    monkeypatch.setattr(bank.db, "attempt", attempt)


def fail_attempt(monkeypatch: pytest.MonkeyPatch, nth: int, message: str = "duplicate key") -> None:
  """The `nth` db.attempt (0-based) fails with a real database error instead of running its statement."""
  calls = {"n": 0}
  real = db.attempt

  async def attempt(session: AsyncSession, run: Callable[[], Awaitable[Any]]) -> Any:
    n = calls["n"]
    calls["n"] += 1
    if n == nth:
      return await real(session, lambda: raise_db_error(session, message))
    return await real(session, run)

  monkeypatch.setattr(bank.db, "attempt", attempt)


def patch_rows(monkeypatch: pytest.MonkeyPatch, when: str, change: Callable[[list[dict[str, Any]]], list[dict[str, Any]]]) -> None:
  """The answer of every db.rows read whose statement contains `when`, passed through `change`."""
  real = db.rows

  async def rows(session: AsyncSession, sql: str, params: Any = None) -> list[dict[str, Any]]:
    found = await real(session, sql, params)
    return change(found) if when in sql else found

  monkeypatch.setattr(bank.db, "rows", rows)


class Statements:
  """A spy on db.one and db.rows: every statement run, in order."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.sql: list[str] = []
    real_one, real_rows = db.one, db.rows

    async def one(session: AsyncSession, sql: str, params: Any = None) -> Any:
      self.sql.append(sql)
      return await real_one(session, sql, params)

    async def rows(session: AsyncSession, sql: str, params: Any = None) -> Any:
      self.sql.append(sql)
      return await real_rows(session, sql, params)

    monkeypatch.setattr(bank.db, "one", one)
    monkeypatch.setattr(bank.db, "rows", rows)

  def touched(self, table: str) -> bool:
    return any(f"FROM {table}" in s or f"UPDATE {table}" in s or f"INTO {table}" in s for s in self.sql)


class Warnings:
  """bank-reconciliation's logger.warn, recorded (the TS spied on the module logger's warn)."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.calls: list[tuple[str, tuple[Any, ...]]] = []
    monkeypatch.setattr(bank.log, "warn", lambda message, *args: self.calls.append((message, args)))


# The read of the bank_line slices other rows hold on a verifikat.
HOLDERS = r"SELECT[^;]*allocated_amount[^;]*FROM (public\.)?transaction_voucher_links"

# The candidate narrowing (bank_account_candidate_entries / bank_account_unlinked_entries), by its SQL.
NARROWING = "settled_here AS MATERIALIZED"


async def sweep(session: AsyncSession, s: Seeded, **options: Any) -> Any:
  return await bank.run_reconciliation(session, s.company_id, s.user_id, **options)


# ── runReconciliation: batch matching ───────────────────────────────────────────────────────────────────────────────


class Transfer:
  """5 000 moved from 1930 to 1940 in one verifikat whose 1930 row is linked already: its 1940 line is a second leg."""

  def __init__(self, session: AsyncSession, s: Seeded, savings: UUID, entry_id: UUID) -> None:
    self.session, self.s, self.savings, self.entry_id = session, s, savings, entry_id

  async def sweep(self, **options: Any) -> Any:
    return await sweep(self.session, self.s, account_number="1940", cash_account_id=str(self.savings), include_unassigned=False, **options)


async def transfer(session: AsyncSession, s: Seeded, number: int = 1) -> Transfer:
  checking = await cash_account(session, s.company_id, "1930", is_primary=True)
  savings = await cash_account(session, s.company_id, "1940")
  entry_id = await entry(session, s, number, bank_lines(5000, "1940", other="1930"), on=D)
  await transaction(session, s, -5000, D, journal_entry_id=entry_id, cash_account_id=checking)
  return Transfer(session, s, savings, entry_id)


class TestRunReconciliation:
  async def test_returns_empty_matches_when_no_unmatched_transactions_exist(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    result = await bank.run_reconciliation(session, tenant.company_id, tenant.user_id)
    assert (result.matches, result.applied) == ([], 0)

  @AT_PIN
  async def test_rejects_when_the_gl_lines_read_fails_so_a_sweep_counts_an_error(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # accounted#115: never a clean run. One unmatched row that would otherwise read as "nothing to match".
    await transaction(session, tenant, 100, D)

    async with failing_statements(session, NARROWING, TIMEOUT, "57014"):
      with pytest.raises(Exception, match="statement timeout"):
        await bank.run_reconciliation(session, tenant.company_id, tenant.user_id)

  async def test_dry_run_returns_matches_without_applying(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    await voucher(session, tenant, 1, 1000)
    tx = await transaction(session, tenant, 1000, D)

    result = await bank.run_reconciliation(session, tenant.company_id, tenant.user_id, dry_run=True)

    assert [m.method for m in result.matches] == ["auto_exact"]
    assert result.applied == 0
    assert (await tx_row(session, tx))["journal_entry_id"] is None

  @AT_PIN
  async def test_matches_what_open_bank_rows_answers_free_of_a_pointer(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # A pointer written on a row booked through a link would anchor it to a second verifikat.
    await voucher(session, tenant, 1, 700)
    other = await voucher(session, tenant, 2, 700)
    linked = await transaction(session, tenant, 700, D)
    await junction(session, tenant, linked, other, 700)
    free = await transaction(session, tenant, 700, D)

    result = await sweep(session, tenant, dry_run=True)

    assert result.candidates == 1
    assert [m.transaction["id"] for m in result.matches] == [str(free)]

  @AT_PIN
  async def test_never_auto_links_a_partially_allocated_verifikat_even_on_its_full_line_amount(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    # A 1:N slice already settles 100 of the -300 line; the read lists it with its remainder for the user. A pointer to
    # it would count the line twice.
    cash = await cash_account(session, tenant.company_id, "1930", is_primary=True)
    partial = await voucher(session, tenant, 1, -300)
    slice_ = await transaction(session, tenant, -100, D, cash_account_id=cash)
    await junction(session, tenant, slice_, partial, -100)
    await transaction(session, tenant, -300, D, cash_account_id=cash)

    result = await sweep(session, tenant, dry_run=True, cash_account_id=str(cash))

    assert result.candidates == 1
    assert result.matches == []

  async def test_applies_matches_when_not_dry_run(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    je = await voucher(session, tenant, 1, -500)
    tx = await transaction(session, tenant, -500, D)

    result = await bank.run_reconciliation(session, tenant.company_id, tenant.user_id, dry_run=False)

    assert (len(result.matches), result.applied, result.errors) == (1, 1, 0)
    assert (await tx_row(session, tx))["journal_entry_id"] == str(je)

  async def test_persists_the_below_threshold_band_as_suggestions_when_persist_suggestions_is_set(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    # Off by 1 öre on the exact date: 0.75, below the 0.9 unattended floor.
    je = await voucher(session, tenant, 1, 1000)
    tx = await transaction(session, tenant, "1000.01", D)

    result = await bank.run_reconciliation(session, tenant.company_id, tenant.user_id, confidence_threshold=0.9, persist_suggestions=True)

    assert (result.applied, result.skipped_below_threshold, result.suggested, result.candidates) == (0, 1, 1, 1)
    assert (await tx_row(session, tx))["potential_journal_entry_id"] == str(je)

  async def test_does_not_count_a_suggestion_whose_optimistic_lock_update_matched_zero_rows(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await voucher(session, tenant, 1, 1000)
    other = await voucher(session, tenant, 2, 1)
    tx = await transaction(session, tenant, "1000.01", D)
    # A concurrent writer booked the row: the journal_entry_id IS NULL guard matches 0 rows.
    ConcurrentWriter(monkeypatch, tx, other)

    result = await bank.run_reconciliation(session, tenant.company_id, tenant.user_id, confidence_threshold=0.9, persist_suggestions=True)

    assert (result.suggested, result.skipped_below_threshold) == (0, 1)

  async def test_counts_a_conflicted_apply_as_an_error_not_applied(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await voucher(session, tenant, 1, -500)
    other = await voucher(session, tenant, 2, -1)
    tx = await transaction(session, tenant, -500, D)
    ConcurrentWriter(monkeypatch, tx, other)

    result = await bank.run_reconciliation(session, tenant.company_id, tenant.user_id, dry_run=False)

    assert (result.applied, result.errors) == (0, 1)
    assert match_log.calls == []

  async def test_applies_only_the_pairs_in_apply_only_intersected_with_the_fresh_match_run(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    await voucher(session, tenant, 1, 1000)
    je2 = await voucher(session, tenant, 2, -500)
    tx1 = await transaction(session, tenant, 1000, D)
    tx2 = await transaction(session, tenant, -500, D)

    result = await bank.run_reconciliation(
      session,
      tenant.company_id,
      tenant.user_id,
      dry_run=False,
      # A pair the matcher never proposed must be ignored, not applied.
      apply_only=[{"transactionId": str(tx2), "journalEntryId": str(je2)}, {"transactionId": str(uuid4()), "journalEntryId": str(uuid4())}],
    )

    assert [m.transaction["id"] for m in result.matches] == [str(tx2)]
    assert (result.applied, result.errors) == (1, 0)
    assert (await tx_row(session, tx1))["journal_entry_id"] is None

  @AT_PIN
  async def test_keeps_only_the_named_verifikats_matches_when_only_journal_entry_ids_is_set(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    # crm#1958
    await voucher(session, tenant, 1, 1000)
    je2 = await voucher(session, tenant, 2, -500)
    tx1 = await transaction(session, tenant, 1000, D)
    await transaction(session, tenant, -500, D)

    result = await sweep(session, tenant, dry_run=False, only_journal_entry_ids=[str(je2)])

    assert [m.gl_line["journal_entry_id"] for m in result.matches] == [str(je2)]
    assert (result.applied, result.errors) == (1, 0)
    assert (await tx_row(session, tx1))["journal_entry_id"] is None

  @AT_PIN
  @pytest.mark.parametrize("named", [1, 0], ids=["the other verifikat comes first in the ledger order", "the named verifikat comes first in the ledger order"])
  async def test_gives_a_named_verifikat_no_row_another_unlinked_verifikat_fits_as_well(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, named: int
  ) -> None:
    # crm#1958: a sweep pairs the row with the first in ledger order; a run for one verifikat leaves the choice to a
    # person, whichever of the two it is.
    entries = [await voucher(session, tenant, number, -500) for number in (1, 2)]
    await transaction(session, tenant, -500, D)

    result = await sweep(session, tenant, dry_run=False, only_journal_entry_ids=[str(entries[named])])

    assert (result.matches, result.applied, result.errors) == ([], 0, 0)

  @AT_PIN
  async def test_gives_a_named_verifikat_no_row_when_two_open_rows_fit_its_line_equally(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    named = await voucher(session, tenant, 1, -500)
    for _ in range(2):
      await transaction(session, tenant, -500, D)

    result = await sweep(session, tenant, dry_run=False, only_journal_entry_ids=[str(named)])

    assert (result.matches, result.applied) == ([], 0)

  @AT_PIN
  async def test_a_weaker_rival_does_not_hold_a_named_verifikat_back(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # The row and the named verifikat share the date (0.95). Another row and another verifikat sit a day off (0.85
    # against either): no rival.
    await voucher(session, tenant, 1, -500, on=date(2026, 6, 14))
    named = await voucher(session, tenant, 2, -500)
    tx = await transaction(session, tenant, -500, D)
    await transaction(session, tenant, -500, date(2026, 6, 16))

    result = await sweep(session, tenant, dry_run=False, confidence_threshold=0.9, only_journal_entry_ids=[str(named)])

    assert [(m.transaction["id"], m.gl_line["journal_entry_id"]) for m in result.matches] == [(str(tx), str(named))]
    assert result.applied == 1

  async def test_a_sweep_that_names_no_verifikat_still_pairs_equal_rows_in_ledger_order(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    await voucher(session, tenant, 1, -500)
    first, second = sorted([uuid4(), uuid4()], key=str)
    for tx_id in (second, first):
      await transaction(session, tenant, -500, D, transaction_id=tx_id)

    result = await sweep(session, tenant, dry_run=True)

    # The rows are read in id order.
    assert [m.transaction["id"] for m in result.matches] == [str(first)]

  async def test_links_a_transfers_second_leg_to_its_own_accounts_row(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # Same amount, same day, nothing rivals it.
    t = await transfer(session, tenant)
    row = await transaction(session, tenant, 5000, D, cash_account_id=t.savings)

    result = await t.sweep(dry_run=False, confidence_threshold=0.9)

    assert [(m.method, m.gl_line["journal_entry_id"]) for m in result.matches] == [("auto_exact", str(t.entry_id))]
    assert result.applied == 1
    assert (await tx_row(session, row))["journal_entry_id"] == str(t.entry_id)

  @AT_PIN
  async def test_leaves_a_second_leg_unlinked_when_two_open_rows_of_its_amount_sit_on_its_day(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    # An ambiguous amount on the second account: neither row is guessed at, in a sweep too. A person picks.
    t = await transfer(session, tenant)
    for _ in range(2):
      await transaction(session, tenant, 5000, D, cash_account_id=t.savings)

    result = await t.sweep(dry_run=False, confidence_threshold=0.9)

    assert (result.candidates, result.matches, result.applied) == (2, [], 0)

  @pytest.mark.parametrize("other_number", [1, pytest.param(3, marks=AT_PIN)], ids=["before it in the ledger order", "after it in the ledger order"])
  async def test_a_second_leg_never_takes_a_row_another_verifikat_books_as_well(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, other_number: int
  ) -> None:
    # That verifikat keeps the pair it always got.
    t = await transfer(session, tenant, number=2)
    deposit = await voucher(session, tenant, other_number, 5000, account="1940")
    await transaction(session, tenant, 5000, D, cash_account_id=t.savings)

    result = await t.sweep(dry_run=True)

    assert [m.gl_line["journal_entry_id"] for m in result.matches] == [str(deposit)]

  async def test_a_weaker_rival_does_not_hold_a_second_leg_back(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # A row a day off fits the leg at 0.85, below its exact pair's 0.95: no rival.
    t = await transfer(session, tenant)
    row = await transaction(session, tenant, 5000, D, cash_account_id=t.savings)
    await transaction(session, tenant, 5000, date(2026, 6, 16), cash_account_id=t.savings)

    result = await t.sweep(dry_run=True)

    assert [(m.transaction["id"], m.method) for m in result.matches] == [(str(row), "auto_exact")]

  async def test_skips_matches_below_confidence_threshold_in_apply_mode_but_still_reports_them(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    await voucher(session, tenant, 1, 1000)  # auto_exact (0.95): above the 0.9 floor
    await voucher(session, tenant, 2, -1000)  # auto_fuzzy (0.75) against -999.99: below it
    tx_exact = await transaction(session, tenant, 1000, D)
    tx_fuzzy = await transaction(session, tenant, "-999.99", D)

    result = await bank.run_reconciliation(session, tenant.company_id, tenant.user_id, dry_run=False, confidence_threshold=0.9)

    # Both matches are REPORTED, only the high-confidence one is applied.
    assert len(result.matches) == 2
    assert (result.applied, result.errors, result.skipped_below_threshold) == (1, 0, 1)
    skipped = next(m for m in result.matches if m.transaction["id"] == str(tx_fuzzy))
    assert skipped.method == "auto_fuzzy"
    assert (await tx_row(session, tx_fuzzy))["journal_entry_id"] is None
    assert (await tx_row(session, tx_exact))["journal_entry_id"] is not None

  async def test_applies_a_match_exactly_at_the_threshold(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # auto_date_range scores exactly 0.85: the floor is inclusive.
    await voucher(session, tenant, 1, 750, on=date(2026, 6, 15))
    await transaction(session, tenant, 750, date(2026, 6, 17))

    result = await bank.run_reconciliation(session, tenant.company_id, tenant.user_id, dry_run=False, confidence_threshold=0.85)

    assert (result.applied, result.skipped_below_threshold) == (1, 0)

  async def test_dry_run_is_unaffected_by_confidence_threshold(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # The preview always shows the full proposal set: filtering happens only on apply.
    await voucher(session, tenant, 1, -1000)
    await transaction(session, tenant, "-999.99", D)

    result = await bank.run_reconciliation(session, tenant.company_id, tenant.user_id, dry_run=True, confidence_threshold=0.9)

    assert [m.method for m in result.matches] == ["auto_fuzzy"]
    assert (result.applied, result.skipped_below_threshold) == (0, 0)

  async def test_applies_every_match_including_fuzzy_when_no_threshold_is_given(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # The legacy behavior.
    await voucher(session, tenant, 1, -1000)
    await transaction(session, tenant, "-999.99", D)

    result = await bank.run_reconciliation(session, tenant.company_id, tenant.user_id, dry_run=False)

    assert (result.applied, result.errors, result.skipped_below_threshold) == (1, 0, 0)

  async def test_ignores_apply_only_on_dry_runs_and_returns_the_full_match_set(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    await voucher(session, tenant, 1, 1000)
    await transaction(session, tenant, 1000, D)

    result = await bank.run_reconciliation(session, tenant.company_id, tenant.user_id, dry_run=True, apply_only=[])

    assert (len(result.matches), result.applied) == (1, 0)

  @AT_PIN
  async def test_hands_the_applied_links_to_the_learner_as_automatic_in_one_batch(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, learner: Learner
  ) -> None:
    # crm#1746
    je = await voucher(session, tenant, 1, -500)
    tx = await transaction(session, tenant, -500, D)

    result = await sweep(session, tenant, dry_run=False)

    assert result.applied == 1
    assert learner.many.calls == [((session, tenant.company_id, [{"transactionId": str(tx), "journalEntryId": str(je)}], "automatic"), {})]

  async def test_teaches_nothing_from_a_dry_run(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, learner: Learner) -> None:
    await voucher(session, tenant, 1, -500)
    await transaction(session, tenant, -500, D)

    result = await sweep(session, tenant, dry_run=True)

    assert len(result.matches) == 1
    assert learner.many.calls == []


# ── The candidate lists: each verifikat judged once (crm#2150) ──────────────────────────────────────────────────────


def candidate_line(line: UUID, je: UUID, on: date, number: int, series: str = "A", **over: Any) -> dict[str, Any]:
  return {
    "line_id": line,
    "journal_entry_id": je,
    "debit_amount": Decimal(100),
    "credit_amount": Decimal(0),
    "line_description": None,
    "entry_date": on,
    "voucher_number": number,
    "voucher_series": series,
    "entry_description": "Test entry",
    "source_type": "import",
    "remaining_amount": None,
    **over,
  }


def one_line_each(count: int) -> list[dict[str, Any]]:
  """One line on the account for each of `count` verifikat, dated and numbered out of id order."""
  return [
    candidate_line(UUID(int=100_000 + (i * 7919) % count), UUID(int=i + 1), date(2026, 1 + i % 12, 1 + i % 28), 1 + (i * 31) % 97, debit_amount=Decimal(100 + i))
    for i in range(count)
  ]


def rpc_order(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """The candidate RPCs' order: ORDER BY entry_date, voucher_number, line_id."""
  return sorted(lines, key=lambda line: (line["entry_date"], line["voucher_number"], line["line_id"].bytes))


def ids_of(lines: list[dict[str, Any]]) -> list[str]:
  return [str(line["line_id"]) for line in lines]


class CandidateDb:
  """The two halves of a candidate read over `lines`, in place of api.reconciliation.candidates' four functions: the
  narrowing names the verifikat, the predicate answers the lines of the ones it is handed. `calls` lists every read
  with its arguments."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch, lines: list[dict[str, Any]], *, fail_slices: bool = False) -> None:
    self.lines, self.fail_slices = lines, fail_slices
    self.calls: list[tuple[str, tuple[Any, ...], list[UUID] | None]] = []
    for name in ("bank_account_unlinked_entries", "bank_account_candidate_entries"):
      monkeypatch.setattr(candidates, name, self._narrowing(name))
    for name in ("bank_account_unlinked_lines", "bank_account_candidate_lines"):
      monkeypatch.setattr(candidates, name, self._predicate(name))

  def _narrowing(self, name: str) -> Callable[..., Awaitable[list[UUID]]]:
    async def read(session: AsyncSession, company_id: Any, *args: Any) -> list[UUID]:
      self.calls.append((name, (str(company_id), *args), None))
      return list(dict.fromkeys(line["journal_entry_id"] for line in self.lines))

    return read

  def _predicate(self, name: str) -> Callable[..., Awaitable[list[dict[str, Any]]]]:
    async def read(session: AsyncSession, company_id: Any, *args: Any) -> list[dict[str, Any]]:
      *window, handed = args
      self.calls.append((name, (str(company_id), *window), list(handed)))
      if self.fail_slices:
        await raise_db_error(session, "connection reset", "08006")
      wanted = {str(i) for i in handed}
      return rpc_order([line for line in self.lines if str(line["journal_entry_id"]) in wanted])

    return read

  def slices(self) -> list[list[UUID]]:
    return [handed for _, _, handed in self.calls if handed is not None]


class TestTheCandidateLists:
  @AT_PIN
  async def test_reads_the_narrowing_once_and_hands_each_verifikat_to_the_predicate_once_in_slices_of_at_most_500(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    lines = one_line_each(1201)
    fake = CandidateDb(monkeypatch, lines)

    read = await bank.fetch_unlinked_gl_lines(session, tenant.company_id, "1940", "2026-01-01", "2026-12-31")

    window = (str(tenant.company_id), "1940", date(2026, 1, 1), date(2026, 12, 31))
    assert [(name, args) for name, args, _ in fake.calls] == [("bank_account_unlinked_entries", window), *[("bank_account_unlinked_lines", window)] * 3]
    assert [len(handed) for handed in fake.slices()] == [500, 500, 201]
    handed = [i for part in fake.slices() for i in part]
    assert len(handed) == 1201
    assert set(handed) == {line["journal_entry_id"] for line in lines}
    assert len(read) == 1201

  @AT_PIN
  async def test_answers_every_line_in_the_rpcs_order_entry_date_voucher_number_then_line_id(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    lines = one_line_each(1201)
    # Two series on one day with the same number: line_id decides, as in Postgres.
    lines.append(candidate_line(UUID(int=900_002), UUID(int=5000), date(2026, 3, 3), 4, "B"))
    lines.append(candidate_line(UUID(int=900_001), UUID(int=5001), date(2026, 3, 3), 4, "A"))
    CandidateDb(monkeypatch, lines)

    read = await bank.fetch_unlinked_gl_lines(session, tenant.company_id)

    assert ids_of(read) == ids_of(rpc_order(lines))

  @AT_PIN
  async def test_reads_every_line_when_one_slice_holds_a_verifikat_with_more_lines_than_a_page(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # PostgREST cut an answer at 1 000 rows, so the TS paged the slice; one statement answers them all here.
    big = [candidate_line(UUID(int=200_000 + i), UUID(int=7000), date(2026, 5, 5), 9) for i in range(1200)]
    lines = [*one_line_each(10), *big]
    fake = CandidateDb(monkeypatch, lines)

    read = await bank.fetch_unlinked_gl_lines(session, tenant.company_id)

    assert ids_of(read) == ids_of(rpc_order(lines))
    assert len(fake.slices()) == 1

  @AT_PIN
  async def test_asks_nothing_more_when_the_window_has_no_verifikat_on_the_account(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    fake = CandidateDb(monkeypatch, [])

    assert await bank.fetch_unlinked_gl_lines(session, tenant.company_id) == []
    assert [name for name, _, _ in fake.calls] == ["bank_account_unlinked_entries"]

  @AT_PIN
  @pytest.mark.parametrize("read", [NARROWING, "hits AS MATERIALIZED"], ids=["the narrowing", "a slice"])
  async def test_throws_a_failed_read_with_its_sqlstate_so_a_run_counts_an_error(self, session: AsyncSession, tenant: Seeded, read: str) -> None:
    # accounted#115: never "nothing to match".
    await voucher(session, tenant, 1, 100)

    async with failing_statements(session, read, TIMEOUT, "57014"):
      with pytest.raises(Exception, match="statement timeout") as failed:
        await bank.fetch_unlinked_gl_lines(session, tenant.company_id)

    assert error_cause_tag(failed.value) == "57014"

  @AT_PIN
  async def test_asks_for_no_further_slice_once_one_has_failed(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = CandidateDb(monkeypatch, one_line_each(3001), fail_slices=True)

    with pytest.raises(Exception, match="connection reset") as failed:
      await bank.fetch_unlinked_gl_lines(session, tenant.company_id)

    assert error_cause_tag(failed.value) == "08006"
    # Seven slices of 500. The TS had three in flight when the first failed; one session runs them one at a time.
    assert len(fake.slices()) == 1

  @AT_PIN
  async def test_reads_the_matching_candidates_through_their_own_halves_include_matched_on_both_the_count_a_number(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    lines = [{**line, "linked_transaction_count": str(i % 3)} for i, line in enumerate(one_line_each(600))]
    fake = CandidateDb(monkeypatch, lines)

    read = await bank.fetch_gl_lines_for_matching(session, tenant.company_id, "1930", None, "2026-12-31", True)

    args = (str(tenant.company_id), "1930", None, date(2026, 12, 31), True)
    assert [(name, called) for name, called, _ in fake.calls] == [("bank_account_candidate_entries", args), *[("bank_account_candidate_lines", args)] * 2]
    assert ids_of(read) == ids_of(rpc_order(lines))
    assert [line["linked_transaction_count"] for line in read] == [int(line["linked_transaction_count"]) for line in rpc_order(lines)]

  async def test_keeps_the_matching_read_lenient_a_failed_read_is_no_candidates(self, session: AsyncSession, tenant: Seeded) -> None:
    await voucher(session, tenant, 1, 100)
    assert len(await bank.fetch_gl_lines_for_matching(session, tenant.company_id)) == 1

    async with failing_statements(session, "journal_entry_lines", "boom", "XX000"):
      assert await bank.fetch_gl_lines_for_matching(session, tenant.company_id) == []


# ── manualLink ──────────────────────────────────────────────────────────────────────────────────────────────────────

IBAN = "SE4550000000058398257466"


def sibling(cash_id: UUID, ledger: str, *, live: bool, released: bool) -> dict[str, Any]:
  return {"id": str(cash_id), "ledger_account": ledger, "currency": "SEK", "live": live, "released": released}


async def link(session: AsyncSession, s: Seeded, tx: UUID | str, je: UUID | str, account: str = "1930", **options: Any) -> dict[str, Any]:
  """manualLink on the basis a person's own link records, unless `options` says otherwise."""
  return await bank.manual_link(session, s.company_id, str(tx), str(je), s.user_id, account, **{"link_basis": "user_confirmed", **options})


@pytest.fixture
def underlag(monkeypatch: pytest.MonkeyPatch) -> Recorder:
  """propagateUnderlagForBookedTransaction, spied on: it has its own tests; here only when manualLink asks for it."""
  propagate = Recorder()
  monkeypatch.setattr(inbox_underlag, "propagate_underlag_for_booked_transaction", propagate)
  return propagate


class TestManualLink:
  async def test_rejects_when_transaction_not_found(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    je = await voucher(session, tenant, 1, 1000)
    result = await link(session, tenant, uuid4(), je)
    assert (result["success"], result["error"], result["code"]) == (False, "Transaktionen kunde inte hittas.", "TRANSACTION_NOT_FOUND")

  async def test_rejects_when_transaction_is_already_linked_to_a_live_posted_entry(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    existing = await voucher(session, tenant, 1, 1000)
    je = await voucher(session, tenant, 2, 1000)
    tx = await transaction(session, tenant, 1000, D, journal_entry_id=existing)

    result = await link(session, tenant, tx, je)

    assert (result["success"], result["error"], result["code"]) == (False, "Transaktionen är redan kopplad till en verifikation.", "TRANSACTION_ALREADY_LINKED")

  async def test_refuses_an_ignored_transaction_by_name_before_any_write(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The CHECK constraint used to answer "Försök igen".
    je = await voucher(session, tenant, 1, 1000)
    tx = await transaction(session, tenant, 1000, D, is_ignored=True)
    statements = Statements(monkeypatch)

    result = await link(session, tenant, tx, je)

    assert result == {"success": False, "error": "Transaktionen är ignorerad. Återställ den innan du kopplar.", "code": "TRANSACTION_IGNORED"}
    # Nothing past the transaction read: no verifikat lookup, no write.
    assert not statements.touched("journal_entries")
    assert not any(s.lstrip().startswith("UPDATE") for s in statements.sql)

  async def test_tells_a_missing_verifikat_a_reversed_one_and_a_draft_apart(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    tx = await transaction(session, tenant, 1000, D)
    reversed_ = await voucher(session, tenant, 1, 1000)
    await reverse(session, tenant, reversed_, 2, bank_lines(-1000))
    draft = await entry(session, tenant, 0, bank_lines(1000), on=D, status="draft")

    assert await link(session, tenant, tx, uuid4()) == {"success": False, "code": "ENTRY_NOT_FOUND", "error": "Verifikationen kunde inte hittas."}
    assert await link(session, tenant, tx, reversed_) == {
      "success": False,
      "code": "ENTRY_REVERSED",
      "error": "Verifikationen är makulerad och kan inte kopplas.",
    }
    assert await link(session, tenant, tx, draft) == {"success": False, "code": "ENTRY_NOT_POSTED", "error": "Verifikationen är inte bokförd ännu."}

  async def test_re_links_a_transaction_stranded_on_a_reversed_entry(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # #988: a pointer at a reversed entry (storno/correction left it behind) reads as "utan koppling".
    stale = await voucher(session, tenant, 1, 1000)
    tx = await transaction(session, tenant, 1000, D, journal_entry_id=stale)
    await reverse(session, tenant, stale, 2, bank_lines(-1000))
    je = await voucher(session, tenant, 3, 1000)

    assert (await link(session, tenant, tx, je))["success"] is True
    assert (await tx_row(session, tx))["journal_entry_id"] == str(je)

  async def test_rejects_when_journal_entry_has_no_line_on_the_selected_account(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    je = await entry(session, tenant, 1, (L("1510", debit_amount=1000), L("3001", credit_amount=1000)), on=D)
    tx = await transaction(session, tenant, 1000, D)

    result = await link(session, tenant, tx, je)

    assert (result["success"], result["error"], result["code"]) == (False, "Verifikationen saknar rad på 1930", "NOT_SETTLED")

  async def test_rejects_when_the_transaction_belongs_to_a_different_cash_account(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    ca_1931 = await cash_account(session, tenant.company_id, "1931")
    je = await voucher(session, tenant, 1, 1000)
    tx = await transaction(session, tenant, 1000, D, cash_account_id=ca_1931)

    result = await link(session, tenant, tx, je)

    assert (result["success"], result["error"], result["code"]) == (False, "Transaktionen hör till 1931, inte 1930", "TRANSACTION_OTHER_ACCOUNT")

  async def test_succeeds_when_all_validations_pass(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # Line on the selected account.
    je = await voucher(session, tenant, 1, 1000)
    tx = await transaction(session, tenant, 1000, D)

    assert (await link(session, tenant, tx, je))["success"] is True
    row = await tx_row(session, tx)
    assert (row["journal_entry_id"], row["reconciliation_method"], row["is_business"]) == (str(je), "manual", True)

  async def test_anchors_the_rows_underlag_to_the_verifikat_a_person_or_an_agent_chose(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, underlag: Recorder
  ) -> None:
    # crm#1101: a document pinned in a booking dialog whose duplicate guard ended in "Matcha mot verifikatet" stayed off
    # the existing verifikat.
    je = await voucher(session, tenant, 1, 1000)
    tx = await transaction(session, tenant, 1000, D)

    assert (await link(session, tenant, tx, je, anchor_underlag=True))["success"] is True
    assert underlag.calls == [((session, tenant.company_id, str(tx), str(je)), {})]

  async def test_leaves_the_rows_underlag_on_the_row_unless_the_caller_asks(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, underlag: Recorder
  ) -> None:
    # An anchor outlives Koppla bort: the auto-link after an invoice is linked to its voucher, a confirmed suggestion and
    # bulk-applied proposals call without the option.
    je = await voucher(session, tenant, 1, 1000)
    tx = await transaction(session, tenant, 1000, D)

    assert (await link(session, tenant, tx, je))["success"] is True
    assert underlag.calls == []

  async def test_anchors_nothing_when_the_link_did_not_happen(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, underlag: Recorder, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    je = await voucher(session, tenant, 1, 1000)
    winner = await voucher(session, tenant, 2, 1000)
    tx = await transaction(session, tenant, 1000, D)
    ConcurrentWriter(monkeypatch, tx, winner)

    assert (await link(session, tenant, tx, je, anchor_underlag=True))["code"] == "LINK_RACE"
    assert underlag.calls == []

  async def test_refuses_a_row_anchored_through_a_bank_line_junction_row_even_with_a_null_pointer(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # Bulk-book, 1:N split.
    split_a = await voucher(session, tenant, 1, 1000)
    je = await voucher(session, tenant, 2, 1000)
    tx = await transaction(session, tenant, 1000, D)
    await junction(session, tenant, tx, split_a, 1000)
    statements = Statements(monkeypatch)

    result = await link(session, tenant, tx, je)

    assert (result["success"], result["error"], result["code"]) == (False, "Transaktionen är redan kopplad till en verifikation.", "TRANSACTION_ALREADY_LINKED")
    assert not statements.touched("journal_entries")

  async def test_does_not_treat_a_residual_bookings_other_junction_row_as_a_link(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # The row stays re-linkable after a storno.
    residual = await voucher(session, tenant, 1, 5)
    je = await voucher(session, tenant, 2, 1000)
    tx = await transaction(session, tenant, 1000, D)
    await junction(session, tenant, tx, residual, 5, role="other")

    assert (await link(session, tenant, tx, je))["success"] is True

  async def test_rejects_when_a_concurrent_linker_won_the_race(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    je = await voucher(session, tenant, 1, 1000)
    winner = await voucher(session, tenant, 2, 1000)
    tx = await transaction(session, tenant, 1000, D)
    # Another session linked the transaction between our read and this write.
    ConcurrentWriter(monkeypatch, tx, winner)

    result = await link(session, tenant, tx, je)

    assert (result["success"], result["error"], result["code"]) == (False, "Transaktionen är redan kopplad till en verifikation.", "LINK_RACE")
    assert (await tx_row(session, tx))["journal_entry_id"] == str(winner)

  @AT_PIN
  async def test_names_a_link_the_bank_anchor_guard_refused_at_the_write_instead_of_try_again(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    # A verifikat changed since the read.
    je = await voucher(session, tenant, 1, 1000)
    tx = await transaction(session, tenant, 1000, D)
    await failing_writes(session, "transactions", "BEFORE UPDATE OF journal_entry_id", "BANK_ANCHOR_SETTLEMENT_CHANGED", "PT409")

    result = await link(session, tenant, tx, je)

    assert (result["success"], result["code"]) == (False, "BANK_ANCHOR_REFUSED")
    assert result["error"].startswith("Kopplingen nekades")

  async def test_keeps_write_failed_for_any_other_write_error(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    je = await voucher(session, tenant, 1, 1000)
    tx = await transaction(session, tenant, 1000, D)
    await failing_writes(session, "transactions", "BEFORE UPDATE OF journal_entry_id", TIMEOUT, "57014")

    assert await link(session, tenant, tx, je) == {"success": False, "error": "Kunde inte koppla transaktionen. Försök igen.", "code": "WRITE_FAILED"}

  async def test_succeeds_for_a_bound_transaction_when_the_account_matches(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    ca_1930 = await cash_account(session, tenant.company_id, "1930")
    # A row without an IBAN has no siblings.
    install_fakes(monkeypatch, siblings={"own": sibling(ca_1930, "1930", live=False, released=True), "siblings": []})
    je = await voucher(session, tenant, 1, 1000)
    tx = await transaction(session, tenant, 1000, D, cash_account_id=ca_1930)

    assert (await link(session, tenant, tx, je))["success"] is True

  async def test_links_a_transaction_stranded_on_an_orphaned_row_to_a_voucher_on_the_live_sibling_ledger_and_re_points_it(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # #1643: stamped on the orphaned reconnect row (1931, no connection); the verifikat is booked on the live 1940 row
    # of the same physical account (same IBAN, an active connection).
    orphan = await cash_account(session, tenant.company_id, "1931", iban=IBAN)
    live = await cash_account(session, tenant.company_id, "1940", iban=IBAN)
    install_fakes(
      monkeypatch, siblings={"own": sibling(orphan, "1931", live=False, released=True), "siblings": [sibling(live, "1940", live=True, released=False)]}
    )
    je = await voucher(session, tenant, 1, "217.04", account="1940")
    tx = await transaction(session, tenant, "217.04", D, cash_account_id=orphan)

    assert (await link(session, tenant, tx, je, "1931"))["success"] is True
    # The locked UPDATE that stamps the link moves the row to the live sibling.
    row = await tx_row(session, tx)
    assert (row["journal_entry_id"], row["cash_account_id"]) == (str(je), str(live))

  async def test_does_not_re_point_when_the_voucher_line_is_on_the_transactions_own_ledger(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    orphan = await cash_account(session, tenant.company_id, "1931", iban=IBAN)
    live = await cash_account(session, tenant.company_id, "1940", iban=IBAN)
    install_fakes(
      monkeypatch, siblings={"own": sibling(orphan, "1931", live=False, released=True), "siblings": [sibling(live, "1940", live=True, released=False)]}
    )
    je = await voucher(session, tenant, 1, "217.04", account="1931")
    tx = await transaction(session, tenant, "217.04", D, cash_account_id=orphan)

    assert (await link(session, tenant, tx, je, "1931"))["success"] is True
    assert (await tx_row(session, tx))["cash_account_id"] == str(orphan)

  async def test_rejects_a_voucher_whose_only_bank_line_is_on_another_currency_pocket_of_the_same_iban(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The EUR pocket shares the IBAN but is another account: no sibling, the line check stays on 1931.
    sek = await cash_account(session, tenant.company_id, "1931", iban=IBAN)
    await cash_account(session, tenant.company_id, "1932", currency="EUR", iban=IBAN)
    install_fakes(monkeypatch, siblings={"own": sibling(sek, "1931", live=True, released=False), "siblings": []})
    je = await voucher(session, tenant, 1, 1000, account="1932")
    tx = await transaction(session, tenant, 1000, D, cash_account_id=sek)

    result = await link(session, tenant, tx, je, "1931")

    assert (result["success"], result["error"]) == (False, "Verifikationen saknar rad på 1931")
    assert (await tx_row(session, tx))["journal_entry_id"] is None

  async def test_refuses_a_voucher_that_sits_only_on_a_sibling_that_is_not_the_live_row(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # #1643 round 4: the transaction synced onto the live 1940 row; the voucher was booked on the now-revoked 1931.
    live = await cash_account(session, tenant.company_id, "1940", iban=IBAN)
    orphan = await cash_account(session, tenant.company_id, "1931", iban=IBAN)
    install_fakes(
      monkeypatch, siblings={"own": sibling(live, "1940", live=True, released=False), "siblings": [sibling(orphan, "1931", live=False, released=True)]}
    )
    je = await voucher(session, tenant, 1, -1000, account="1931")
    tx = await transaction(session, tenant, -1000, D, cash_account_id=live)

    result = await link(session, tenant, tx, je, "1940")

    assert (result["success"], result["error"]) == (
      False,
      "Verifikationen är bokförd på 1931, som inte är transaktionens konto (1940). Rätta verifikationen eller flytta transaktionen först.",
    )
    assert (await tx_row(session, tx))["journal_entry_id"] is None

  async def test_refuses_to_link_an_expired_own_row_to_a_voucher_only_on_a_demoted_twin(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # #1643 rounds 3-4: 1930 on an expired connection (renewable consent) beside a demoted manual twin 1931.
    expired = await cash_account(session, tenant.company_id, "1930", iban=IBAN)
    demoted = await cash_account(session, tenant.company_id, "1931", iban=IBAN)
    install_fakes(
      monkeypatch, siblings={"own": sibling(expired, "1930", live=False, released=False), "siblings": [sibling(demoted, "1931", live=False, released=True)]}
    )
    je = await voucher(session, tenant, 1, -1000, account="1931")
    tx = await transaction(session, tenant, -1000, D, cash_account_id=expired)

    result = await link(session, tenant, tx, je, "1930")

    assert result["success"] is False
    assert "bokförd på 1931" in result["error"]
    assert (await tx_row(session, tx))["journal_entry_id"] is None

  async def test_re_points_to_the_live_sibling_when_the_voucher_touches_a_dead_twin_and_the_live_twin(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # #1643 round 4: lines on the revoked 1931 and the live 1940, none on the demoted 1930 the row sits on; whatever
    # the line order, the destination is 1940.
    ca_1930 = await cash_account(session, tenant.company_id, "1930", iban=IBAN)
    ca_1931 = await cash_account(session, tenant.company_id, "1931", iban=IBAN)
    ca_1940 = await cash_account(session, tenant.company_id, "1940", iban=IBAN)
    install_fakes(
      monkeypatch,
      siblings={
        "own": sibling(ca_1930, "1930", live=False, released=True),
        "siblings": [sibling(ca_1931, "1931", live=False, released=True), sibling(ca_1940, "1940", live=True, released=False)],
      },
    )
    je = await entry(session, tenant, 1, (L("1931", credit_amount=1000), L("1940", debit_amount=1000)), on=D)
    tx = await transaction(session, tenant, 1000, D, cash_account_id=ca_1930)

    assert (await link(session, tenant, tx, je, "1930"))["success"] is True
    row = await tx_row(session, tx)
    assert (row["journal_entry_id"], row["cash_account_id"]) == (str(je), str(ca_1940))

  async def test_re_points_to_the_sibling_the_voucher_was_booked_on_when_both_rows_are_live(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # #1643 round 2: 1930 and 1931 both enabled on one active connection.
    ca_1930 = await cash_account(session, tenant.company_id, "1930", iban=IBAN)
    ca_1931 = await cash_account(session, tenant.company_id, "1931", iban=IBAN)
    install_fakes(
      monkeypatch, siblings={"own": sibling(ca_1930, "1930", live=True, released=False), "siblings": [sibling(ca_1931, "1931", live=True, released=False)]}
    )
    je = await voucher(session, tenant, 1, -1000, account="1931")
    tx = await transaction(session, tenant, -1000, D, cash_account_id=ca_1930)

    assert (await link(session, tenant, tx, je, "1930"))["success"] is True
    row = await tx_row(session, tx)
    assert (row["journal_entry_id"], row["cash_account_id"]) == (str(je), str(ca_1931))

  async def test_re_points_to_the_sibling_the_voucher_was_booked_on_when_neither_row_is_live(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # #1643 round 2: full disconnect, both rows demoted to manual with the IBAN kept.
    ca_1931 = await cash_account(session, tenant.company_id, "1931", iban=IBAN)
    ca_1940 = await cash_account(session, tenant.company_id, "1940", iban=IBAN)
    install_fakes(
      monkeypatch, siblings={"own": sibling(ca_1931, "1931", live=False, released=True), "siblings": [sibling(ca_1940, "1940", live=False, released=True)]}
    )
    je = await voucher(session, tenant, 1, "217.04", account="1940")
    tx = await transaction(session, tenant, "217.04", D, cash_account_id=ca_1931)

    assert (await link(session, tenant, tx, je, "1931"))["success"] is True
    row = await tx_row(session, tx)
    assert (row["journal_entry_id"], row["cash_account_id"]) == (str(je), str(ca_1940))

  async def test_still_rejects_a_voucher_with_no_line_on_the_account_or_any_sibling_ledger(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    orphan = await cash_account(session, tenant.company_id, "1931", iban=IBAN)
    live = await cash_account(session, tenant.company_id, "1940", iban=IBAN)
    install_fakes(
      monkeypatch, siblings={"own": sibling(orphan, "1931", live=False, released=True), "siblings": [sibling(live, "1940", live=True, released=False)]}
    )
    je = await entry(session, tenant, 1, (L("1510", debit_amount=1000), L("3001", credit_amount=1000)), on=D)
    tx = await transaction(session, tenant, 1000, D, cash_account_id=orphan)

    result = await link(session, tenant, tx, je, "1931")

    assert (result["success"], result["error"]) == (False, "Verifikationen saknar rad på 1931 eller 1940")

  async def test_allows_n_to_1_within_the_bank_leg_a_row_that_fits_in_what_the_linked_rows_leave_links(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    # Several bank transactions may settle one verifikat (a salary run paid in several transfers) as long as they fit in
    # it (GitHub #3507).
    je = await voucher(session, tenant, 1, 1000)
    await transaction(session, tenant, 600, D, journal_entry_id=je)
    tx2 = await transaction(session, tenant, 400, D)

    assert (await link(session, tenant, tx2, je))["success"] is True


  # crm#1746: a link teaches its bank text.
  @AT_PIN
  async def test_teaches_the_bank_text_at_once_from_a_pair_the_caller_chose(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, underlag: Recorder, learner: Learner
  ) -> None:
    je = await voucher(session, tenant, 1, 1000)
    tx = await transaction(session, tenant, 1000, D)

    assert (await link(session, tenant, tx, je, anchor_underlag=True))["success"] is True
    assert learner.one.calls == [((session, tenant.company_id, {"transactionId": str(tx), "journalEntryId": str(je)}, "explicit"), {})]

  @AT_PIN
  async def test_waits_for_a_repetition_on_a_pair_the_system_guessed(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, learner: Learner
  ) -> None:
    # A confirmed suggestion, the invoice auto-link.
    je = await voucher(session, tenant, 1, 1000)
    tx = await transaction(session, tenant, 1000, D)

    assert (await link(session, tenant, tx, je, link_basis="rule_amount_date"))["success"] is True
    assert learner.one.calls == [((session, tenant.company_id, {"transactionId": str(tx), "journalEntryId": str(je)}, "automatic"), {})]

  @AT_PIN
  async def test_leaves_the_link_standing_when_learning_fails(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, underlag: Recorder, learner: Learner
  ) -> None:
    # The learner logs its failed read and answers so.
    learner.one.result = {"outcome": "failed"}
    je = await voucher(session, tenant, 1, 1000)
    tx = await transaction(session, tenant, 1000, D)

    assert await link(session, tenant, tx, je, anchor_underlag=True) == {"success": True}
    assert len(learner.one.calls) == 1

  async def test_teaches_nothing_when_the_link_did_not_happen(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, learner: Learner) -> None:
    je = await voucher(session, tenant, 1, 1000)

    assert (await link(session, tenant, uuid4(), je))["success"] is False
    assert learner.one.calls == []


# ── manualLink: room on the verifikat's bank leg (GitHub #3507) ─────────────────────────────────────────────────────


class Leg:
  """A verifikat A17 on a cash account, the rows that hold it already, and the row being linked."""

  def __init__(self, session: AsyncSession, s: Seeded, cash: UUID, account: str, currency: str, je: UUID) -> None:
    self.session, self.s, self.cash, self.account, self.currency, self.je = session, s, cash, account, currency, je

  async def hold(self, amount: Any, cash: UUID | None = None) -> UUID:
    """A row whose pointer names the verifikat."""
    return await transaction(self.session, self.s, amount, D, currency=self.currency, journal_entry_id=self.je, cash_account_id=cash or self.cash)

  async def link(self, amount: Any, **options: Any) -> tuple[dict[str, Any], str | None]:
    """Link a free row of `amount`: the answer, and the pointer the row ends with."""
    tx = await transaction(self.session, self.s, amount, D, currency=self.currency, cash_account_id=self.cash)
    result = await link(self.session, self.s, tx, self.je, self.account, **options)
    return result, (await tx_row(self.session, tx))["journal_entry_id"]

  async def takes(self, amount: Any, **options: Any) -> None:
    assert await self.link(amount, **options) == ({"success": True}, str(self.je))

  async def refuses(self, amount: Any, **options: Any) -> str:
    result, pointer = await self.link(amount, **options)
    assert (result["success"], result["code"], pointer) == (False, "VOUCHER_BANK_LEG_CONSUMED", None)
    return result["error"]


async def leg(session: AsyncSession, s: Seeded, *lines: L, account: str = "1930", currency: str = "SEK") -> Leg:
  cash = await cash_account(session, s.company_id, account, currency=currency, is_primary=currency == "SEK")
  return Leg(session, s, cash, account, currency, await entry(session, s, 17, lines, on=D))


SALE = bank_lines(2800)


def both_ways(money_in: int, money_out: int) -> tuple[L, ...]:
  """One verifikat that moves 1930 both ways."""
  return (*bank_lines(money_in), *bank_lines(-money_out))


class TestManualLinkBankLegRoom:
  @AT_PIN
  async def test_refuses_a_second_payment_of_the_same_amount_on_a_verifikat_a_first_one_already_settles_in_full(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    # The reported shape.
    a17 = await leg(session, tenant, *SALE)
    await a17.hold(2800)

    error = await a17.refuses(2800)

    assert "Verifikat A17 bokför 2800 på 1930" in error
    assert "bokför den som ett eget verifikat" in error

  @AT_PIN
  async def test_refuses_a_payout_on_a_verifikat_that_books_nothing_in_kredit_on_the_account_naming_the_way_through(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    # crm#1583: before the write.
    a17 = await leg(session, tenant, *SALE)

    result, pointer = await a17.link("-64.5")

    assert (result["success"], result["code"], pointer) == (False, "BANK_ANCHOR_REFUSED", None)
    assert "Verifikat A17 bokför inget uttag (kredit) på 1930" in result["error"]

  @AT_PIN
  async def test_counts_a_bank_line_slice_like_a_pointer(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # A bulk-booked samlingsverifikat.
    a17 = await leg(session, tenant, *SALE)
    held = await transaction(session, tenant, 2800, D, cash_account_id=a17.cash)
    await junction(session, tenant, held, a17.je, 2800)

    await a17.refuses(2800)

  @pytest.mark.parametrize(
    ("holding", "links"),
    [(0, True), (1, True), pytest.param(2, False, marks=AT_PIN)],
    ids=["the first instalment", "the second instalment", "a third instalment the verifikat no longer has room for"],
  )
  async def test_instalments_of_1_400_against_one_2_800_payout(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, holding: int, links: bool
  ) -> None:
    a17 = await leg(session, tenant, *bank_lines(-2800))
    for _ in range(holding):
      await a17.hold(-1400)

    await (a17.takes(-1400) if links else a17.refuses(-1400))

  @AT_PIN
  async def test_is_sign_aware_a_deposit_never_takes_the_room_a_payout_leaves_nor_the_other_way_round(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    # In 2 800, out 500. The deposit side is taken; the payout side is free.
    a17 = await leg(session, tenant, *both_ways(2800, 500))
    await a17.hold(2800)

    await a17.refuses(100)
    await a17.takes(-500)

  async def test_takes_the_rows_of_a_verifikat_that_moves_the_account_both_ways_in_any_order(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    # Without per-direction room the 3 000 row, linked after the -200 one, would not fit in the 2 800 net.
    a17 = await leg(session, tenant, *both_ways(3000, 200))
    await a17.hold(-200)

    await a17.takes(3000)

  async def test_does_not_count_a_leg_held_by_a_row_on_another_cash_account(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # The TS held the other leg with +2 800; the anchor guard wants a debet line on 1940 for that, so A17 has one.
    a17 = await leg(session, tenant, *SALE, *bank_lines(2800, "1940"))
    await a17.hold(2800, await cash_account(session, tenant.company_id, "1940"))

    await a17.takes(2800)

  @AT_PIN
  async def test_measures_a_foreign_account_in_its_own_currency_never_the_sek_figure(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    # 1 000 EUR booked at 11.50: the SEK column says 11 500.
    a17 = await leg(session, tenant, *bank_lines(11500, "1932", currency="EUR", amount_in_currency=1000), account="1932", currency="EUR")
    await a17.hold(500)

    await a17.takes(500)  # half of it held: the other 500 EUR still fits
    await a17.refuses(1000)

  @AT_PIN
  async def test_takes_the_first_row_of_a_verifikat_it_cannot_measure_in_the_row_currency_and_refuses_a_second_one(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    # A line with no amount in EUR (a SIE import): no room to compute.
    a17 = await leg(session, tenant, *bank_lines(11500, "1932"), account="1932", currency="EUR")

    await a17.takes(1000)
    await a17.refuses(1000)

  @AT_PIN
  async def test_lets_a_residual_booked_in_the_same_act_take_the_rows_past_the_verifikat(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    # Booked 2 000 in, 1 000 already held by an instalment; the second arrived as 1 005: 5 kr interest booked right after.
    a17 = await leg(session, tenant, *bank_lines(2000))
    await a17.hold(1000)

    await a17.refuses(1005)
    await a17.takes(1005, bank_leg_overrun=5)

  async def test_keeps_the_matchers_one_ore_fuzzy_band(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # A row 0.01 above the verifikat still links.
    a17 = await leg(session, tenant, *SALE)

    await a17.takes("2800.01")

  @AT_PIN
  async def test_does_not_link_when_the_holders_cannot_be_read(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    a17 = await leg(session, tenant, *SALE)

    async with failing_statements(session, HOLDERS, TIMEOUT, "57014"):
      result, pointer = await a17.link(2800)

    assert (result["code"], pointer) == ("WRITE_FAILED", None)


# ── linkTransactionToVouchers: ONE bank row over SEVERAL verifikat (1:N, #1553) ─────────────────────────────────────


class Split:
  """Two utlägg verifikat, each crediting 1930: -500 (A11) and -300 (A12), and a free -800 row."""

  def __init__(self, e1: UUID, e2: UUID, tx: UUID) -> None:
    self.e1, self.e2, self.tx = e1, e2, tx


async def split_setup(session: AsyncSession, s: Seeded, *, amount: Any = -800, e2_status: str = "posted", e2_account: str = "1930", **tx_kwargs: Any) -> Split:
  e1 = await voucher(session, s, 11, -500)
  if e2_status == "reversed":
    e2 = await voucher(session, s, 12, -300, account=e2_account)
    await reverse(session, s, e2, 13, bank_lines(300, e2_account))
  else:
    e2 = await entry(session, s, 12, bank_lines(-300, e2_account), on=D, status=e2_status)
  tx = await transaction(session, s, amount, D, **tx_kwargs)
  return Split(e1, e2, tx)


async def split(session: AsyncSession, s: Seeded, sp: Split, allocations: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
  return await bank.link_transaction_to_vouchers(session, s.company_id, str(sp.tx), allocations, s.user_id, "1930", **kwargs)


async def payment(session: AsyncSession, s: Seeded, tx: UUID, je: UUID | None) -> UUID:
  """An invoice payment the bank row paid, on verifikat `je` (or none)."""
  payment_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoice_payments (id, user_id, company_id, invoice_id, payment_date, amount, transaction_id, journal_entry_id)
      VALUES (:id, :u, :c, :i, :d, 800, :t, :je)
    """),
    {"id": payment_id, "u": s.user_id, "c": s.company_id, "i": await invoice(session, s), "d": D, "t": tx, "je": je},
  )
  return payment_id


async def payment_rows(session: AsyncSession, s: Seeded) -> list[dict[str, Any]]:
  return await db.rows(session, "SELECT * FROM invoice_payments WHERE company_id = :c ORDER BY id", {"c": s.company_id})


def both(sp: Split) -> list[dict[str, Any]]:
  return [{"journal_entry_id": str(sp.e1)}, {"journal_entry_id": str(sp.e2)}]


async def refused_split(session: AsyncSession, s: Seeded, sp: Split) -> dict[str, Any]:
  """The split over E1 and E2 when it links nothing: the refusal, the row checked untouched."""
  before = await tx_row(session, sp.tx)
  result = await split(session, s, sp, both(sp))
  assert result["success"] is False
  assert await tx_row(session, sp.tx) == before
  return result


class TestLinkTransactionToVouchers:
  @AT_PIN
  @pytest.mark.parametrize("source_type", ["opening_balance", "storno"])
  async def test_refuses_an_opening_balance_or_a_storno_as_a_slice_it_is_no_bank_movement(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, source_type: str
  ) -> None:
    sp = await split_setup(session, tenant)
    e2 = await voucher(session, tenant, 13, -300, source_type=source_type)

    result = await refused_split(session, tenant, Split(sp.e1, e2, sp.tx))

    assert result["code"] == "ENTRY_NOT_BANK_MOVEMENT"

  async def test_links_one_row_to_two_verifikat_pointer_null_one_signed_bank_line_slice_each_one_matched_event_each(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    sp = await split_setup(session, tenant)
    reconciled: list[str] = []

    def on_reconciled(payload: Any, _session: Any) -> None:
      reconciled.append(payload.journal_entry_id)

    unsubscribe = event_bus.on("transaction.reconciled", on_reconciled)
    try:
      result = await split(session, tenant, sp, [{"journal_entry_id": str(sp.e1), "amount": -500}, {"journal_entry_id": str(sp.e2), "amount": -300}])
    finally:
      unsubscribe()

    assert result == {"success": True, "allocations": [{"journal_entry_id": str(sp.e1), "amount": -500}, {"journal_entry_id": str(sp.e2), "amount": -300}]}
    # The lock: pointer explicitly NULL, method manual, business, proposal cleared.
    row = await tx_row(session, sp.tx)
    assert (row["journal_entry_id"], row["reconciliation_method"], row["is_business"], row["potential_journal_entry_id"]) == (None, "manual", True, None)
    # Both slices, one bank_line row each.
    assert await links_of(session, sp.tx) == [(str(sp.e1), Decimal(-500), "bank_line"), (str(sp.e2), Decimal(-300), "bank_line")]
    # Behandlingshistorik row with every slice.
    [(user_id, tx_id, action, opts)] = match_log.calls
    assert (user_id, tx_id, action, opts["matchMethod"]) == (tenant.user_id, str(sp.tx), "matched", "manual")
    assert opts["newState"]["journal_entry_ids"] == [str(sp.e1), str(sp.e2)]
    assert reconciled == [str(sp.e1), str(sp.e2)]

  @AT_PIN
  async def test_names_every_slice_user_confirmed(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # The link_basis half of the case above: a split is named slice by slice.
    sp = await split_setup(session, tenant)

    assert (await split(session, tenant, sp, both(sp)))["success"] is True

    found = await session.execute(text("SELECT link_basis, link_evidence FROM transaction_voucher_links WHERE transaction_id = :t"), {"t": sp.tx})
    assert [tuple(r) for r in found] == [("user_confirmed", None)] * 2

  async def test_defaults_an_omitted_slice_to_the_verifikats_net_line_on_the_account(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    sp = await split_setup(session, tenant)

    result = await split(session, tenant, sp, both(sp))

    assert result["success"] is True
    assert result["allocations"] == [{"journal_entry_id": str(sp.e1), "amount": -500}, {"journal_entry_id": str(sp.e2), "amount": -300}]
    assert len(await links_of(session, sp.tx)) == 2

  async def test_dry_run_validates_and_resolves_the_slices_without_writing(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    sp = await split_setup(session, tenant)

    result = await split(session, tenant, sp, both(sp), dry_run=True)

    assert result["success"] is True
    assert len(result["allocations"]) == 2
    assert (await tx_row(session, sp.tx))["reconciliation_method"] is None
    assert await links_of(session, sp.tx) == []

  async def test_refuses_when_the_slices_do_not_sum_to_the_transaction_amount_writing_nothing(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    sp = await split_setup(session, tenant, amount=-900)

    result = await split(session, tenant, sp, both(sp))

    assert (result["success"], result["error"]) == (False, "Fördelningen (-800) stämmer inte med transaktionens belopp (-900).")
    assert (await tx_row(session, sp.tx))["reconciliation_method"] is None
    assert await links_of(session, sp.tx) == []

  @AT_PIN
  async def test_refuses_a_slice_with_the_wrong_sign_for_the_verifikats_bank_line(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    sp = await split_setup(session, tenant)

    result = await split(session, tenant, sp, [{"journal_entry_id": str(sp.e1), "amount": 500}, {"journal_entry_id": str(sp.e2), "amount": -1300}])

    assert (result["success"], result["error"]) == (False, "Beloppet för verifikat A11 har fel riktning: verifikatet bokför -500 på 1930.")

  @AT_PIN
  async def test_refuses_a_slice_larger_than_the_verifikats_bank_line(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    sp = await split_setup(session, tenant, amount=-1000)

    result = await split(session, tenant, sp, [{"journal_entry_id": str(sp.e1), "amount": -700}, {"journal_entry_id": str(sp.e2), "amount": -300}])

    assert (result["success"], result["error"]) == (False, "Beloppet för verifikat A11 (-700) är större än verifikatets rad på 1930 (-500).")

  @AT_PIN
  async def test_refuses_a_zero_slice(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    sp = await split_setup(session, tenant)

    result = await split(session, tenant, sp, [{"journal_entry_id": str(sp.e1), "amount": 0}, {"journal_entry_id": str(sp.e2), "amount": -800}])

    assert (result["success"], result["error"]) == (False, "Beloppet för verifikat A11 får inte vara 0.")

  async def test_refuses_fewer_than_two_verifikat_and_the_same_verifikat_twice_before_reading_anything(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    statements = Statements(monkeypatch)
    e1, tx = str(uuid4()), str(uuid4())

    one = await bank.link_transaction_to_vouchers(session, tenant.company_id, tx, [{"journal_entry_id": e1}], tenant.user_id)
    assert one == {"success": False, "error": "En delning kräver minst två verifikat.", "code": "INVALID_SPLIT"}
    dup = await bank.link_transaction_to_vouchers(session, tenant.company_id, tx, [{"journal_entry_id": e1}, {"journal_entry_id": e1}], tenant.user_id)
    assert dup == {"success": False, "error": "Samma verifikat förekommer flera gånger i fördelningen.", "code": "INVALID_SPLIT"}
    assert statements.sql == []

  @AT_PIN
  async def test_refuses_a_split_over_more_than_max_bank_row_split_verifikat_before_reading_anything(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    statements = Statements(monkeypatch)
    too_many = [{"journal_entry_id": str(uuid4())} for _ in range(MAX_BANK_ROW_SPLIT + 1)]

    result = await bank.link_transaction_to_vouchers(session, tenant.company_id, str(uuid4()), too_many, tenant.user_id)

    assert result == {"success": False, "error": f"En delning kan omfatta högst {MAX_BANK_ROW_SPLIT} verifikat.", "code": "INVALID_SPLIT"}
    assert statements.sql == []

  @AT_PIN
  async def test_links_a_rot_rut_payout_of_138_verifikat(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # crm#1144: one Skatteverket payout row, one payment verifikat per invoice, 138 x 500 kr. The TS also read them in
    # slices that kept each PostgREST URL short; an id array has no such limit.
    ids = [str(await voucher(session, tenant, 100 + i, 500)) for i in range(138)]
    tx = await transaction(session, tenant, 69000, D)

    result = await bank.link_transaction_to_vouchers(session, tenant.company_id, str(tx), [{"journal_entry_id": i} for i in ids], tenant.user_id, "1930")

    assert result["success"] is True
    assert result["allocations"] == [{"journal_entry_id": i, "amount": 500} for i in ids]
    assert len(await links_of(session, tx)) == 138

  async def test_refuses_a_transaction_that_is_already_booked_junction_row_live_pointer_payment_row_or_ignored(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    sp = await split_setup(session, tenant)
    other = await voucher(session, tenant, 20, -800)

    # Junction row (bulk-book or an earlier split).
    junction_tx = await transaction(session, tenant, -800, D)
    await junction(session, tenant, junction_tx, other, -800)
    r = await bank.link_transaction_to_vouchers(session, tenant.company_id, str(junction_tx), both(sp), tenant.user_id)
    assert (r["error"], r["code"]) == ("Transaktionen är redan kopplad till en verifikation.", "TRANSACTION_ALREADY_LINKED")

    # Live pointer.
    live_tx = await transaction(session, tenant, -800, D, journal_entry_id=other)
    r = await bank.link_transaction_to_vouchers(session, tenant.company_id, str(live_tx), both(sp), tenant.user_id)
    assert (r["error"], r["code"]) == ("Transaktionen är redan kopplad till en verifikation.", "TRANSACTION_ALREADY_LINKED")

    # Ignored.
    ignored_tx = await transaction(session, tenant, -800, D, is_ignored=True)
    r = await bank.link_transaction_to_vouchers(session, tenant.company_id, str(ignored_tx), both(sp), tenant.user_id)
    assert (r["error"], r["code"]) == ("Transaktionen är ignorerad. Återställ den innan du kopplar.", "TRANSACTION_IGNORED")

  @AT_PIN
  async def test_refuses_a_transaction_a_payment_on_a_live_verifikat_books(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # The payment-row half of the case above (match-invoice / match-batch): the anchor is bank_row_anchors' "payment".
    sp = await split_setup(session, tenant)
    await payment(session, tenant, sp.tx, await voucher(session, tenant, 7, -800))

    result = await refused_split(session, tenant, sp)

    assert result["code"] == "TRANSACTION_ALREADY_LINKED"
    assert "fakturabetalning på verifikat A7" in result["error"]
    assert "makulera det verifikatet först" in result["error"]

  @AT_PIN
  async def test_refuses_when_the_payment_anchors_cannot_be_read(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # The unreadable half of the case above: never taken for a free row.
    sp = await split_setup(session, tenant)

    async with failing_statements(session, "bank_row_anchors", "timeout", "57014"):
      result = await refused_split(session, tenant, sp)

    assert result["code"] == "WRITE_FAILED"

  @AT_PIN
  async def test_links_a_row_whose_only_payment_rows_carry_no_live_verifikat_and_leaves_those_payment_rows_alone(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    # crm#1827: no payment anchor stands in bank_row_anchors, so the row is open in every list, and the verifikat that
    # book the money can take it.
    sp = await split_setup(session, tenant)
    paid = await payment(session, tenant, sp.tx, None)
    before = await payment_rows(session, tenant)

    result = await split(session, tenant, sp, both(sp))

    assert result == {"success": True, "allocations": [{"journal_entry_id": str(sp.e1), "amount": -500}, {"journal_entry_id": str(sp.e2), "amount": -300}]}
    assert len(await links_of(session, sp.tx)) == 2
    # No payment row is moved or removed.
    assert [r["id"] for r in before] == [str(paid)]
    assert await payment_rows(session, tenant) == before

  async def test_re_links_a_row_stranded_on_a_reversed_entry_locking_on_the_stale_pointer(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    # #988
    stale = await voucher(session, tenant, 30, -800)
    sp = await split_setup(session, tenant, journal_entry_id=stale)
    await reverse(session, tenant, stale, 31, bank_lines(800))

    result = await split(session, tenant, sp, both(sp))

    assert result["success"] is True
    # The stale pointer was the lock (the row was not NULL): it is cleared and the slices hold the link.
    assert (await tx_row(session, sp.tx))["journal_entry_id"] is None
    assert len(await links_of(session, sp.tx)) == 2

  @AT_PIN
  async def test_refuses_a_verifikat_that_is_not_posted_reversed_outside_the_company_or_without_a_line_on_the_account(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    sp = await split_setup(session, tenant, e2_status="draft")
    r = await split(session, tenant, sp, both(sp))
    assert (r["error"], r["code"]) == ("Verifikat A12 är inte bokförd ännu.", "ENTRY_NOT_POSTED")

  @AT_PIN
  async def test_refuses_a_reversed_verifikat_by_its_code(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    sp = await split_setup(session, tenant, e2_status="reversed")
    r = await split(session, tenant, sp, both(sp))
    assert (r["error"], r["code"]) == ("Verifikat A12 är makulerat och kan inte kopplas.", "ENTRY_REVERSED")

  async def test_names_the_verifikat_that_is_not_inside_the_company(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # Only one of the two ids comes back inside the company: the message names the one that did not.
    e1 = await voucher(session, tenant, 11, -500)
    elsewhere = await seed_company(session)
    e2 = await voucher(session, elsewhere, 12, -300)
    tx = await transaction(session, tenant, -800, D)
    r = await bank.link_transaction_to_vouchers(
      session, tenant.company_id, str(tx), [{"journal_entry_id": str(e1)}, {"journal_entry_id": str(e2)}], tenant.user_id
    )
    assert (r["error"], r["code"]) == (f"Verifikationen {e2} kunde inte hittas.", "ENTRY_NOT_FOUND")

  @AT_PIN
  async def test_refuses_a_verifikat_without_a_line_on_the_account(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # E2 books nothing on 1930 (its bank line is on 1940).
    sp = await split_setup(session, tenant, e2_account="1940")
    r = await split(session, tenant, sp, both(sp))
    assert (r["error"], r["code"]) == ("Verifikat A12 saknar rad på 1930", "NOT_SETTLED")

  async def test_refuses_when_the_transaction_belongs_to_another_cash_account(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    ca_1940 = await cash_account(session, tenant.company_id, "1940")
    sp = await split_setup(session, tenant, cash_account_id=ca_1940)

    result = await split(session, tenant, sp, both(sp))

    assert result == {"success": False, "error": "Transaktionen hör till 1940, inte 1930", "code": "TRANSACTION_OTHER_ACCOUNT"}

  async def test_reports_a_lost_race_as_already_linked_and_inserts_nothing(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    sp = await split_setup(session, tenant)
    winner = await voucher(session, tenant, 40, -800)
    # The lock UPDATE matches nothing: a concurrent linker got there first.
    ConcurrentWriter(monkeypatch, sp.tx, winner)

    result = await split(session, tenant, sp, both(sp))

    assert result == {"success": False, "error": "Transaktionen är redan kopplad till en verifikation.", "code": "LINK_RACE"}
    assert await links_of(session, sp.tx) == []

  async def test_rolls_the_lock_back_when_the_junction_insert_fails(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    sp = await split_setup(session, tenant)
    before = await tx_row(session, sp.tx)
    fail_attempt(monkeypatch, nth=1)  # 0 is the lock UPDATE, 1 the junction insert

    result = await split(session, tenant, sp, both(sp))

    assert result == {"success": False, "error": "Kunde inte koppla transaktionen. Försök igen.", "code": "WRITE_FAILED"}
    assert await links_of(session, sp.tx) == []
    # The compensating restore put the row back exactly: pointer, method and is_business as they were (all NULL).
    after = await tx_row(session, sp.tx)
    assert (after["journal_entry_id"], after["reconciliation_method"], after["is_business"]) == (None, None, None)
    assert after == before
    assert match_log.calls == []

  async def test_accepts_a_mixed_sign_split_a_payment_and_a_netted_credit_note(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # Agent feedback seq 853921: -100 out of the bank = -120 paid on one verifikat, +20 credited on another.
    e1 = await voucher(session, tenant, 11, -120)
    e2 = await voucher(session, tenant, 12, 20)
    sp = Split(e1, e2, await transaction(session, tenant, -100, D))

    result = await split(session, tenant, sp, both(sp))

    assert result == {"success": True, "allocations": [{"journal_entry_id": str(e1), "amount": -120}, {"journal_entry_id": str(e2), "amount": 20}]}
    assert await links_of(session, sp.tx) == [(str(e1), Decimal(-120), "bank_line"), (str(e2), Decimal(20), "bank_line")]

  # Agent feedback seq 877706: a bank-anchor refusal is no retryable write failure, and each has its own reason.
  @AT_PIN
  @pytest.mark.parametrize(
    ("name", "reason"),
    [
      ("BANK_ANCHOR_SETTLEMENT_CHANGED", "Kopplingen nekades: verifikationen bokför inte beloppet"),
      ("BANK_ANCHOR_CASH_ACCOUNT_CHANGED", "bankkonto finns inte längre"),
      ("BANK_ANCHOR_SPLIT_UNBALANCED", "blir inte tillsammans transaktionens belopp"),
      ("BANK_ANCHOR_BINDING_IN_USE", "redan kopplad på det konto där den ligger"),
      ("BANK_ANCHOR_SOMETHING_NEW", "stämmer inte längre med varandra"),
    ],
  )
  async def test_reports_a_bank_anchor_refusal_as_bank_anchor_refused_with_its_own_reason_never_try_again(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, name: str, reason: str
  ) -> None:
    sp = await split_setup(session, tenant)
    await failing_writes(session, "transaction_voucher_links", "BEFORE INSERT", name, "PT409")

    result = await refused_split(session, tenant, sp)  # the lock is rolled back

    assert result["code"] == "BANK_ANCHOR_REFUSED"
    assert result["error"].startswith("Kopplingen nekades")
    assert reason in result["error"]
    assert "försök igen" not in result["error"].lower()
    assert await links_of(session, sp.tx) == []

  @AT_PIN
  async def test_caps_a_slice_at_what_other_rows_leave_of_the_verifikat_and_defaults_an_omitted_slice_to_that_remainder(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    # Another row holds -200 of E1's -500. E2's slice on another cash account is not this account's share.
    await cash_account(session, tenant.company_id, "1930", is_primary=True)
    other_cash = await cash_account(session, tenant.company_id, "1940")
    e1 = await voucher(session, tenant, 11, -500)
    e2 = await entry(session, tenant, 12, (*bank_lines(-300), *bank_lines(-300, "1940")), on=D)
    holder = await transaction(session, tenant, -200, D)
    await junction(session, tenant, holder, e1, -200)
    elsewhere = await transaction(session, tenant, -300, D, cash_account_id=other_cash)
    await junction(session, tenant, elsewhere, e2, -300)

    sp = Split(e1, e2, await transaction(session, tenant, -600, D))
    r = await split(session, tenant, sp, both(sp), dry_run=True)
    assert r == {"success": True, "allocations": [{"journal_entry_id": str(e1), "amount": -300}, {"journal_entry_id": str(e2), "amount": -300}]}

    sp = Split(e1, e2, await transaction(session, tenant, -800, D))
    r = await split(session, tenant, sp, [{"journal_entry_id": str(e1), "amount": -500}, {"journal_entry_id": str(e2), "amount": -300}], dry_run=True)
    assert r == {
      "success": False,
      "error": (
        "Beloppet för verifikat A11 (-500) är större än det som återstår av verifikatets rad på 1930 (-300): resten är redan kopplad till andra transaktioner."
      ),
      "code": "OVER_ALLOCATED",
    }

  @AT_PIN
  @pytest.mark.parametrize("held_by", ["slice", "pointer"])
  async def test_refuses_a_verifikat_other_rows_already_settle_in_full(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, held_by: str
  ) -> None:
    # Two TS cases: a bank_line slice, and a row linked 1:1 by its pointer (GitHub #3507).
    sp = await split_setup(session, tenant)
    if held_by == "slice":
      await junction(session, tenant, await transaction(session, tenant, -300, D), sp.e2, -300)
    else:
      await transaction(session, tenant, -300, D, journal_entry_id=sp.e2)

    assert await refused_split(session, tenant, sp) == {
      "success": False,
      "error": "Verifikat A12 är redan helt kopplat på 1930 till andra transaktioner.",
      "code": "OVER_ALLOCATED",
    }

  @AT_PIN
  async def test_does_not_link_when_the_held_slices_cannot_be_read(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    sp = await split_setup(session, tenant)

    async with failing_statements(session, HOLDERS, "boom", "XX000"):
      result = await refused_split(session, tenant, sp)

    assert result["code"] == "WRITE_FAILED"

  async def test_keeps_write_failed_for_a_pt409_that_is_not_a_bank_anchor_refusal(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    sp = await split_setup(session, tenant)
    await failing_writes(session, "transaction_voucher_links", "BEFORE INSERT", "CASH_ACCOUNT_OPERATION_BUSY", "PT409")

    assert (await refused_split(session, tenant, sp))["code"] == "WRITE_FAILED"


# ── unlinkReconciliation ────────────────────────────────────────────────────────────────────────────────────────────


class TestUnlinkReconciliation:
  async def test_rejects_when_transaction_has_no_reconciliation_method(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # A categorization-created entry.
    je = await voucher(session, tenant, 1, 1000)
    tx = await transaction(session, tenant, 1000, D, journal_entry_id=je, reconciliation_method=None)

    result = await bank.unlink_reconciliation(session, tenant.company_id, str(tx), tenant.user_id)

    assert result["success"] is False
    assert "Cannot unlink" in result["error"]

  @AT_PIN
  async def test_codes_every_refusal_so_the_doors_answer_them_typed(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # PH 194. LINK_IS_BOOKING and NOT_LINKED are the codes the TS asserts in the two cases beside this one.
    je = await voucher(session, tenant, 1, 1000)
    booked = await transaction(session, tenant, 1000, D, journal_entry_id=je, reconciliation_method=None)
    free = await transaction(session, tenant, 1000, D, reconciliation_method="manual")
    linked = await transaction(session, tenant, 1000, D, journal_entry_id=je)

    async def refusal(tx: UUID) -> dict[str, Any]:
      result = await bank.unlink_reconciliation(session, tenant.company_id, str(tx), tenant.user_id)
      assert result["success"] is False
      return result

    assert (await refusal(booked))["code"] == "LINK_IS_BOOKING"
    assert (await refusal(free))["code"] == "NOT_LINKED"
    assert (await refusal(uuid4()))["code"] == "TRANSACTION_NOT_FOUND"
    for statement, message, code in ((r"^\s*SELECT[^;]*FROM transactions", TIMEOUT, "57014"), (r"^\s*UPDATE transactions", "permission denied", "42501")):
      async with failing_statements(session, statement, message, code):
        result = await refusal(linked)
      assert result["code"] == "DB_ERROR"
      assert error_cause_tag(result["cause"]) == code

  async def test_succeeds_when_reconciliation_method_is_set(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    je = await voucher(session, tenant, 1, 1000)
    tx = await transaction(session, tenant, 1000, D, journal_entry_id=je, reconciliation_method="auto_exact")

    result = await bank.unlink_reconciliation(session, tenant.company_id, str(tx), tenant.user_id)

    assert result["success"] is True
    assert (await tx_row(session, tx))["journal_entry_id"] is None

  async def test_unlinks_a_split_row_and_reports_every_verifikat_it_was_anchored_to(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # #1553: no pointer, junction rows only; they are read BEFORE the delete.
    a = await voucher(session, tenant, 1, -500)
    b = await voucher(session, tenant, 2, -300)
    tx = await transaction(session, tenant, -800, D, reconciliation_method="manual")
    await junction(session, tenant, tx, a, -500)
    await junction(session, tenant, tx, b, -300)

    result = await bank.unlink_reconciliation(session, tenant.company_id, str(tx), tenant.user_id)

    assert result == {"success": True, "previousJournalEntryIds": [str(a), str(b)]}
    assert await links_of(session, tx) == []

  async def test_still_refuses_a_row_with_neither_pointer_nor_junction_rows(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    tx = await transaction(session, tenant, -800, D, reconciliation_method="manual")

    result = await bank.unlink_reconciliation(session, tenant.company_id, str(tx), tenant.user_id)

    assert (result["success"], result["error"]) == (False, "Transaction is not linked to any journal entry")

  async def test_attributes_the_audit_log_row_to_the_acting_user_not_the_company(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # unlinkReconciliation used to pass companyId where logMatchEvent expects userId.
    je = await voucher(session, tenant, 1, 1000)
    tx = await transaction(session, tenant, 1000, D, journal_entry_id=je, reconciliation_method="manual")

    result = await bank.unlink_reconciliation(session, tenant.company_id, str(tx), tenant.user_id)

    assert result["success"] is True
    assert len(match_log.calls) == 1
    assert match_log.calls[0][0] == tenant.user_id


# ── getReconciliationStatus ─────────────────────────────────────────────────────────────────────────────────────────


async def ib(session: AsyncSession, s: Seeded, number: int, amount: Any, on: date = date(2026, 1, 1), **kwargs: Any) -> UUID:
  """An opening-balance verifikat putting `amount` on 1930 (against 2099)."""
  return await entry(session, s, number, bank_lines(amount, other="2099"), on=on, source_type="opening_balance", **kwargs)


async def status(session: AsyncSession, s: Seeded, *args: Any, **kwargs: Any) -> dict[str, Any]:
  return await bank.get_reconciliation_status(session, s.company_id, *args, **kwargs)


async def correction_chain(session: AsyncSession, s: Seeded, original_amount: int, corrected_amount: int) -> tuple[UUID, UUID, UUID]:
  """correctEntry's end state on 1930: the original reversed by a storno, and the posted correction."""
  original = await voucher(session, s, 1, original_amount, on=date(2026, 3, 1))
  storno = await reverse(session, s, original, 2, bank_lines(-original_amount, other="3001"), on=date(2026, 3, 2))
  correction = await entry(session, s, 3, bank_lines(corrected_amount, other="2081"), on=date(2026, 3, 2), source_type="correction", correction_of_id=original)
  return original, storno, correction


async def eur_account_with_a_sek_ib(session: AsyncSession, s: Seeded) -> UUID:
  """A EUR account whose IB carries kronor only, and one linked 100 EUR deposit on 2026-03-05."""
  eur = await cash_account(session, s.company_id, "1932", currency="EUR")
  await entry(session, s, 1, bank_lines(3450, "1932", other="2099"), on=date(2026, 1, 1), source_type="opening_balance")
  je = await entry(session, s, 2, bank_lines(1150, "1932", currency="EUR", amount_in_currency=100), on=date(2026, 3, 5))
  await transaction(session, s, 100, date(2026, 3, 5), currency="EUR", journal_entry_id=je, cash_account_id=eur)
  return eur


class TestGetReconciliationStatus:
  async def test_reads_exactly_the_account_scope_and_window_it_was_given(self, session: AsyncSession, tenant: Seeded) -> None:
    # The TS asserted the facts RPC's arguments; each row here is one that a dropped argument would count.
    eur = await cash_account(session, tenant.company_id, "1932", currency="EUR")
    other_eur = await cash_account(session, tenant.company_id, "1933", currency="EUR")
    fp_2025 = await fiscal_year(session, tenant, 2025)
    await entry(session, tenant, 1, bank_lines(1150, "1932", currency="EUR", amount_in_currency=100), on=D)
    await entry(session, tenant, 2, bank_lines(23, "1932", currency="EUR", amount_in_currency=2), on=date(2025, 6, 1), fiscal_period_id=fp_2025)  # window
    await voucher(session, tenant, 3, 4)  # account
    await transaction(session, tenant, 100, D, currency="EUR", cash_account_id=eur)
    await transaction(session, tenant, 8, date(2025, 6, 1), currency="EUR", cash_account_id=eur)  # window
    await transaction(session, tenant, 16, D, currency="EUR", cash_account_id=other_eur)  # cash account
    await transaction(session, tenant, 32, D, currency="EUR")  # include_unassigned
    await transaction(session, tenant, 64, D)  # currency

    st = await status(session, tenant, "2026-01-01", "2026-12-31", "1932", "EUR", str(eur), False)

    assert (st["currency"], st["bank_transaction_total"], st["gl_1930_period_movement"]) == ("EUR", 100, 100)

  async def test_reads_an_unbounded_window_and_the_legacy_unscoped_call_as_everything_in_sek_on_1930(self, session: AsyncSession, tenant: Seeded) -> None:
    cash = await cash_account(session, tenant.company_id, "1930", is_primary=True)
    fp_2025 = await fiscal_year(session, tenant, 2025)
    await voucher(session, tenant, 1, 1, on=date(2025, 1, 1), fiscal_period_id=fp_2025)
    await voucher(session, tenant, 2, 2, on=date(2026, 12, 31))
    await transaction(session, tenant, 4, date(2025, 1, 1), cash_account_id=cash)
    await transaction(session, tenant, 8, date(2026, 12, 31))
    await transaction(session, tenant, 16, D, currency="EUR")

    st = await status(session, tenant)

    assert (st["currency"], st["bank_transaction_total"], st["gl_1930_period_movement"]) == ("SEK", 12, 3)

  async def test_refuses_a_scope_it_could_not_have_built_a_filter_from(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    statements = Statements(monkeypatch)

    with pytest.raises(ValueError, match="invalid currency"):
      await status(session, tenant, None, None, "1930", "sek")
    with pytest.raises(ValueError, match="invalid cashAccountId"):
      await status(session, tenant, None, None, "1930", "SEK", "not-a-uuid")
    assert not statements.touched("transactions")

  async def test_throws_when_the_read_fails_rather_than_reporting_an_empty_account(self, session: AsyncSession, tenant: Seeded) -> None:
    async with failing_statements(session, "journal_entry_lines", "boom", "XX000"):
      with pytest.raises(Exception, match="boom"):
        await status(session, tenant)

  async def test_reports_is_reconciled_when_only_the_ib_voucher_is_unmatched_on_1930(self, session: AsyncSession, tenant: Seeded) -> None:
    await ib(session, tenant, 1, 50000)
    je = await voucher(session, tenant, 2, 1000, on=date(2026, 3, 1))
    await transaction(session, tenant, 1000, date(2026, 3, 1), journal_entry_id=je, reconciliation_method="auto_exact")

    st = await status(session, tenant)

    assert st["gl_1930_balance"] == 51000  # includes the IB
    assert st["gl_1930_period_movement"] == 1000  # excludes it
    assert st["gl_1930_opening_balance"] == 50000
    assert (st["bank_transaction_total"], st["difference"], st["is_reconciled"], st["unmatched_gl_line_count"]) == (1000, 0, True, 0)

  async def test_reports_not_reconciled_and_a_non_zero_difference_when_a_real_bank_tx_is_unmatched(self, session: AsyncSession, tenant: Seeded) -> None:
    await ib(session, tenant, 1, 50000)
    je = await voucher(session, tenant, 2, 1000, on=date(2026, 3, 1))
    await transaction(session, tenant, 1000, date(2026, 3, 1), journal_entry_id=je)
    await transaction(session, tenant, 500, date(2026, 3, 2))

    st = await status(session, tenant)

    assert (st["bank_transaction_total"], st["gl_1930_period_movement"], st["gl_1930_opening_balance"]) == (1500, 1000, 50000)
    assert st["difference"] == 500  # bank > GL period movement
    assert (st["is_reconciled"], st["unmatched_transaction_count"], st["unmatched_transaction_total"]) == (False, 1, 500)

  async def test_handles_companies_with_no_ib_on_1930(self, session: AsyncSession, tenant: Seeded) -> None:
    # period_movement == gl_balance
    je = await voucher(session, tenant, 1, 100, on=date(2026, 3, 1))
    await transaction(session, tenant, 100, date(2026, 3, 1), journal_entry_id=je, reconciliation_method="auto_exact")

    st = await status(session, tenant)

    assert (st["gl_1930_opening_balance"], st["gl_1930_period_movement"], st["gl_1930_balance"], st["difference"], st["is_reconciled"]) == (
      0,
      100,
      100,
      0,
      True,
    )

  # MOVED UPSTREAM
  async def test_splits_ib_from_period_movement_via_the_entrys_source_type(self, session: AsyncSession, tenant: Seeded) -> None:
    await ib(session, tenant, 1, 1000)
    await voucher(session, tenant, 2, 200, on=date(2026, 3, 1))

    st = await status(session, tenant)

    assert (st["gl_1930_opening_balance"], st["gl_1930_period_movement"]) == (1000, 200)

  # MOVED UPSTREAM
  async def test_excludes_ignored_transactions_from_the_bank_total_and_difference_surfacing_them_separately(
    self, session: AsyncSession, tenant: Seeded
  ) -> None:
    # A PSD2 reconnect re-imported history: one twin booked, the other IGNORED, plus one real unbooked deposit.
    je = await voucher(session, tenant, 1, 8730, on=date(2026, 3, 1))
    await transaction(session, tenant, 8730, date(2026, 3, 1), journal_entry_id=je)
    await transaction(session, tenant, 8730, date(2026, 3, 1), is_ignored=True)
    await transaction(session, tenant, 500, date(2026, 3, 2))

    st = await status(session, tenant)

    assert st["bank_transaction_total"] == 9230  # 8730 + 500, NOT the ignored twin
    assert (st["ignored_transaction_count"], st["ignored_transaction_total"]) == (1, 8730)
    assert (st["gl_1930_period_movement"], st["difference"]) == (8730, 500)
    assert (st["matched_count"], st["unmatched_transaction_count"], st["is_reconciled"]) == (1, 1, False)

  async def test_reports_is_reconciled_once_everything_non_ignored_is_booked_despite_ignored_rows(self, session: AsyncSession, tenant: Seeded) -> None:
    je = await voucher(session, tenant, 1, 1000, on=date(2026, 3, 1))
    await transaction(session, tenant, 1000, date(2026, 3, 1), journal_entry_id=je, reconciliation_method="auto_exact")
    await transaction(session, tenant, 1000, date(2026, 3, 1), is_ignored=True)

    st = await status(session, tenant)

    assert (st["bank_transaction_total"], st["ignored_transaction_total"], st["difference"], st["unmatched_transaction_count"]) == (1000, 1000, 0, 0)
    assert st["is_reconciled"] is True

  # MOVED UPSTREAM
  async def test_does_not_count_an_ignored_row_that_somehow_retains_a_journal_entry_id_as_matched(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    tx = await transaction(session, tenant, 700, date(2026, 3, 1), is_ignored=True)
    stray = str(uuid4())

    def retain_pointer(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
      for row in rows:
        if row["id"] == str(tx):
          row.update(journal_entry_id=stray, reconciliation_method="manual")
      return rows

    # transactions_is_ignored_no_journal_entry forbids the state; the read answers it.
    patch_rows(monkeypatch, f"SELECT {bank._STATUS_COLUMNS} FROM transactions", retain_pointer)

    st = await status(session, tenant)

    # matched + unmatched partition the reconcilable (non-ignored) set.
    assert (st["matched_count"], st["unmatched_transaction_count"], st["ignored_transaction_count"], st["bank_transaction_total"]) == (0, 0, 1, 0)

  async def test_decomposes_the_difference_into_the_two_work_lists(self, session: AsyncSession, tenant: Seeded) -> None:
    # Unexplained residual 0: a matched 1000 deposit, an unbooked 500 deposit, and a 300 credit voucher with no bank row.
    matched = await voucher(session, tenant, 1, 1000, on=date(2026, 3, 1))
    await voucher(session, tenant, 7, -300, on=date(2026, 3, 1), description="Avgift")
    await transaction(session, tenant, 1000, date(2026, 3, 1), journal_entry_id=matched, reconciliation_method="auto_exact")
    await transaction(session, tenant, 500, date(2026, 3, 2))

    st = await status(session, tenant)

    assert (st["bank_transaction_total"], st["gl_1930_period_movement"], st["difference"]) == (1500, 700, 800)
    # The two lists the user can open account for every krona of it: 800 - 500 + (-300) = 0.
    assert (st["unmatched_transaction_total"], st["unmatched_gl_line_total"], st["unexplained_difference"]) == (500, -300, 0)

  async def test_surfaces_a_residual_when_a_matched_pair_disagrees_in_amount(self, session: AsyncSession, tenant: Seeded) -> None:
    # The bank moved 1000 but the voucher it is matched to books only 900.
    short = await voucher(session, tenant, 1, 900, on=date(2026, 3, 1))
    await transaction(session, tenant, 1000, date(2026, 3, 1), journal_entry_id=short)

    st = await status(session, tenant)

    assert (st["difference"], st["unmatched_transaction_total"], st["unmatched_gl_line_total"], st["unexplained_difference"]) == (100, 0, 0, 100)

  @AT_PIN
  async def test_counts_only_the_remainder_of_a_partially_allocated_verifikat_so_a_netted_credit_note_explains_it(
    self, session: AsyncSession, tenant: Seeded
  ) -> None:
    # Agent feedback seq 854089: a -500 row over -400 in full and -100 of a -300 verifikat; the credit note put +200 back.
    cash = await cash_account(session, tenant.company_id, "1930", is_primary=True)
    on = date(2026, 8, 5)
    whole = await voucher(session, tenant, 1, -400, on=on)
    part = await voucher(session, tenant, 2, -300, on=on)
    await voucher(session, tenant, 3, 200, on=on)
    tx = await transaction(session, tenant, -500, on, cash_account_id=cash, reconciliation_method="manual")
    await junction(session, tenant, tx, whole, -400)
    await junction(session, tenant, tx, part, -100)

    st = await status(session, tenant, None, None, "1930", "SEK", str(cash), True)

    assert (st["difference"], st["unmatched_gl_line_count"]) == (0, 2)
    # -200 left open on the partial verifikat, +200 on the credit note.
    assert (st["unmatched_gl_line_total"], st["unexplained_difference"]) == (0, 0)

  async def test_reports_no_residual_on_a_foreign_account_whose_candidate_lines_carry_no_fx_amount(self, session: AsyncSession, tenant: Seeded) -> None:
    # The candidate read projects neither currency nor amount_in_currency: its lines cannot be expressed in EUR.
    await entry(session, tenant, 8, bank_lines(1150, "1932", currency="EUR", amount_in_currency=100), on=date(2026, 3, 1), description="EU-faktura")
    await transaction(session, tenant, 100, date(2026, 3, 1), currency="EUR")

    st = await status(session, tenant, None, None, "1932", "EUR")

    # Never 0: that would assert the vouchers net to nothing. The count still works.
    assert (st["unmatched_gl_line_total"], st["unexplained_difference"], st["unmatched_gl_line_count"]) == (None, None, 1)
    assert st["currency"] == "EUR"

  # MOVED UPSTREAM
  async def test_reconciles_a_corrected_bank_receipt_and_keeps_gl_1930_balance_equal_to_the_balance_sheet(self, session: AsyncSession, tenant: Seeded) -> None:
    # +25000 booked to the wrong counter-account, corrected via storno; the transaction re-pointed to the correction.
    _, _, correction = await correction_chain(session, tenant, 25000, 25000)
    await transaction(session, tenant, 25000, date(2026, 3, 1), journal_entry_id=correction)

    st = await status(session, tenant)

    # Balance-sheet-equivalent: posted + reversed summed = 25000 - 25000 + 25000.
    assert (st["gl_1930_balance"], st["gl_1930_correction_adjustment"], st["gl_1930_period_movement"]) == (25000, 0, 25000)
    assert (st["bank_transaction_total"], st["difference"], st["is_reconciled"]) == (25000, 0, True)

  async def test_reconciles_an_amount_correction_even_though_the_correction_adjustment_is_non_zero(self, session: AsyncSession, tenant: Seeded) -> None:
    # A 25000 receipt booked as 24000, then corrected to 25000: storno -24000 + correction +25000 = +1000.
    _, _, correction = await correction_chain(session, tenant, 24000, 25000)
    await transaction(session, tenant, 25000, date(2026, 3, 1), journal_entry_id=correction)

    st = await status(session, tenant)

    assert (st["gl_1930_balance"], st["gl_1930_correction_adjustment"], st["gl_1930_period_movement"]) == (25000, 1000, 25000)
    assert (st["bank_transaction_total"], st["difference"], st["is_reconciled"]) == (25000, 0, True)

  # MOVED UPSTREAM
  async def test_reconciles_a_legacy_deposit_still_linked_to_the_reversed_original(self, session: AsyncSession, tenant: Seeded) -> None:
    # Pre-relink data: no reversed-link dropping on the bank side, still nets to zero.
    original = await voucher(session, tenant, 1, 25000, on=date(2026, 3, 1))
    await transaction(session, tenant, 25000, date(2026, 3, 1), journal_entry_id=original)
    await reverse(session, tenant, original, 2, bank_lines(-25000), on=date(2026, 3, 2))
    await entry(session, tenant, 3, bank_lines(25000, other="2081"), on=date(2026, 3, 2), source_type="correction", correction_of_id=original)

    st = await status(session, tenant)

    assert (st["bank_transaction_total"], st["gl_1930_period_movement"], st["difference"], st["is_reconciled"]) == (25000, 25000, 0, True)

  async def test_flags_a_book_only_entry_that_moves_the_bank_balance_with_no_feed_counterpart(self, session: AsyncSession, tenant: Seeded) -> None:
    # Interest the feed import missed, booked debit 1930 / credit 8310: a genuine break.
    await entry(session, tenant, 1, bank_lines(500, other="8310"), on=date(2026, 3, 1))

    st = await status(session, tenant)

    assert (st["gl_1930_period_movement"], st["bank_transaction_total"], st["difference"], st["is_reconciled"]) == (500, 0, -500, False)

  # MOVED UPSTREAM
  async def test_floors_a_full_history_window_at_the_ib_date_so_a_prior_period_cannot_count_the_ib(self, session: AsyncSession, tenant: Seeded) -> None:
    # #751: 2025 movements net to exactly the 2026 IB; without a dateFrom both sides clamp to >= the IB date.
    fp_2025 = await fiscal_year(session, tenant, 2025)
    p1 = await voucher(session, tenant, 1, 6000, on=date(2025, 3, 31), fiscal_period_id=fp_2025)
    await voucher(session, tenant, 2, 4000, on=date(2025, 9, 30), fiscal_period_id=fp_2025)
    await ib(session, tenant, 3, 10000)
    c1 = await voucher(session, tenant, 4, 5000, on=date(2026, 2, 15))
    await transaction(session, tenant, 6000, date(2025, 3, 31), journal_entry_id=p1)
    await transaction(session, tenant, 5000, date(2026, 2, 15), journal_entry_id=c1)

    st = await status(session, tenant)

    assert st["gl_1930_balance"] == 15000  # IB 10000 + 5000, NOT 25000
    assert (st["gl_1930_period_movement"], st["gl_1930_opening_balance"]) == (5000, 10000)
    assert (st["bank_transaction_total"], st["difference"], st["is_reconciled"]) == (5000, 0, True)  # 2025 feed floored out

  # MOVED UPSTREAM
  async def test_floors_at_the_ib_date_even_when_the_caller_passes_a_date_from_earlier_than_the_ib(self, session: AsyncSession, tenant: Seeded) -> None:
    fp_2025 = await fiscal_year(session, tenant, 2025)
    p1 = await voucher(session, tenant, 1, 8000, on=date(2025, 5, 1), fiscal_period_id=fp_2025)
    await ib(session, tenant, 2, 8000)
    c1 = await voucher(session, tenant, 3, 3000, on=date(2026, 4, 10))
    await transaction(session, tenant, 8000, date(2025, 5, 1), journal_entry_id=p1)
    await transaction(session, tenant, 3000, date(2026, 4, 10), journal_entry_id=c1)

    st = await status(session, tenant, "2025-01-01")

    assert (st["gl_1930_period_movement"], st["gl_1930_opening_balance"]) == (3000, 8000)
    assert (st["bank_transaction_total"], st["difference"], st["is_reconciled"]) == (3000, 0, True)

  # MOVED UPSTREAM
  async def test_reconciles_a_mid_period_window_on_movements_alone(self, session: AsyncSession, tenant: Seeded) -> None:
    # dateFrom after the IB date: the IB and Jan/Feb movements are the window's opening position.
    await ib(session, tenant, 1, 9000)
    feb = await voucher(session, tenant, 2, 2000, on=date(2026, 2, 10))
    mar = await voucher(session, tenant, 3, 3000, on=date(2026, 3, 15))
    await transaction(session, tenant, 2000, date(2026, 2, 10), journal_entry_id=feb)
    await transaction(session, tenant, 3000, date(2026, 3, 15), journal_entry_id=mar)

    st = await status(session, tenant, "2026-03-01")

    assert (st["gl_1930_opening_balance"], st["gl_1930_period_movement"], st["bank_transaction_total"], st["difference"], st["is_reconciled"]) == (
      0,
      3000,
      3000,
      0,
      True,
    )

  # MOVED UPSTREAM
  async def test_does_not_count_a_reversed_opening_balance_or_its_storno_as_the_ib(self, session: AsyncSession, tenant: Seeded) -> None:
    # Aktiekapital double-booked as an IB, stornerad and re-booked: reversed IB +25000, storno -25000, live IB +100000.
    wrong = await ib(session, tenant, 1, 25000)
    await reverse(session, tenant, wrong, 2, bank_lines(-25000, other="2099"), on=date(2026, 1, 1))
    await ib(session, tenant, 3, 100000)
    recv = await voucher(session, tenant, 4, 5000, on=date(2026, 1, 15))
    await transaction(session, tenant, 5000, date(2026, 1, 15), journal_entry_id=recv)

    st = await status(session, tenant, "2026-01-01")

    assert st["gl_1930_balance"] == 105000  # the reversed pair nets to zero, as on the BR
    assert (st["gl_1930_opening_balance"], st["gl_1930_period_movement"], st["difference"], st["is_reconciled"]) == (100000, 5000, 0, True)

  # MOVED UPSTREAM
  async def test_does_not_floor_the_window_at_a_reversed_opening_balance_dated_after_the_live_one(self, session: AsyncSession, tenant: Seeded) -> None:
    await ib(session, tenant, 1, 9000)
    jan = await voucher(session, tenant, 2, 1000, on=date(2026, 1, 10))
    wrong = await ib(session, tenant, 3, 400, on=date(2026, 2, 1))
    await reverse(session, tenant, wrong, 4, bank_lines(-400, other="2099"), on=date(2026, 2, 1))
    feb = await voucher(session, tenant, 5, 2000, on=date(2026, 2, 10))
    await transaction(session, tenant, 1000, date(2026, 1, 10), journal_entry_id=jan)
    await transaction(session, tenant, 2000, date(2026, 2, 10), journal_entry_id=feb)

    st = await status(session, tenant)

    assert (st["gl_1930_opening_balance"], st["gl_1930_period_movement"], st["bank_transaction_total"], st["difference"]) == (9000, 3000, 3000, 0)

  async def test_is_not_reconciled_when_two_unmatched_transactions_offset_each_other(self, session: AsyncSession, tenant: Seeded) -> None:
    # +500 and -500 against a zero period movement: two unknowns offsetting is not knowing either (BFL 5 kap).
    await ib(session, tenant, 1, 50000)
    await transaction(session, tenant, 500, date(2026, 3, 5))
    await transaction(session, tenant, -500, date(2026, 3, 6))

    st = await status(session, tenant)

    assert (st["difference"], st["unmatched_transaction_count"], st["is_reconciled"]) == (0, 2, False)
    assert (st["bank_transaction_inflow"], st["bank_transaction_outflow"]) == (500, -500)

  # MOVED UPSTREAM
  async def test_reconciles_a_eur_cash_account_in_eur_not_against_its_sek_ledger_figures(self, session: AsyncSession, tenant: Seeded) -> None:
    # 100 EUR at 11.50: debit_amount holds 1150 SEK, the EUR amount sits in amount_in_currency.
    eur = await cash_account(session, tenant.company_id, "1932", currency="EUR")
    je = await entry(session, tenant, 1, bank_lines(1150, "1932", currency="EUR", amount_in_currency=100), on=date(2026, 3, 5))
    await transaction(session, tenant, 100, date(2026, 3, 5), currency="EUR", journal_entry_id=je, cash_account_id=eur)

    st = await status(session, tenant, None, None, "1932", "EUR")

    assert (st["currency"], st["gl_1930_period_movement"], st["bank_transaction_total"], st["difference"], st["is_reconciled"]) == ("EUR", 100, 100, 0, True)
    assert (st["not_reconcilable_reason"], st["unconvertible_gl_line_count"]) == (None, 0)

  async def test_reports_not_reconcilable_yet_when_a_foreign_account_has_lines_with_no_amount_in_that_currency(
    self, session: AsyncSession, tenant: Seeded
  ) -> None:
    # A SIE-imported / pre-FX line on the EUR account: only a SEK figure.
    eur = await cash_account(session, tenant.company_id, "1932", currency="EUR")
    je = await entry(session, tenant, 1, bank_lines(1150, "1932"), on=date(2026, 3, 5))
    await transaction(session, tenant, 100, date(2026, 3, 5), currency="EUR", journal_entry_id=je, cash_account_id=eur)

    st = await status(session, tenant, None, None, "1932", "EUR")

    assert (st["unconvertible_gl_line_count"], st["not_reconcilable_reason"], st["is_reconciled"]) == (1, "gl_lines_missing_currency_amount", False)

  @AT_PIN
  async def test_reconciles_a_foreign_account_on_its_movement_when_its_opening_balance_is_not_known_in_the_currency(
    self, session: AsyncSession, tenant: Seeded
  ) -> None:
    # The IB is booked in kronor and nothing before it carries the currency either.
    eur = await eur_account_with_a_sek_ib(session, tenant)

    st = await status(session, tenant, "2026-01-01", "2026-12-31", "1932", "EUR", str(eur), False)

    assert (st["gl_1930_period_movement"], st["difference"], st["not_reconcilable_reason"], st["is_reconciled"]) == (100, 0, None, True)
    # The movement is known. The balance and the IB are not, and are not stated.
    assert (st["gl_1930_balance"], st["gl_1930_opening_balance"]) == (None, None)

  @AT_PIN
  async def test_states_no_ledger_balance_at_the_bank_history_start_when_the_opening_balance_is_not_known(
    self, session: AsyncSession, tenant: Seeded
  ) -> None:
    # The bank's history starts with the 100 EUR row; it last reported 400.
    eur = await eur_account_with_a_sek_ib(session, tenant)
    await session.execute(
      text("UPDATE cash_accounts SET balance = 400, balance_updated_at = :at WHERE id = :id"), {"at": datetime(2026, 10, 15, 5, tzinfo=UTC), "id": eur}
    )

    st = await status(session, tenant, "2026-01-01", "2026-12-31", "1932", "EUR", str(eur), False)

    assert (st["saldo_at_start"], st["ledger_balance_before_start"], st["opening_difference"]) == (300, None, None)
    assert st["is_reconciled"] is True

  async def test_rounds_every_figure_to_the_ore(self, session: AsyncSession, tenant: Seeded) -> None:
    # The TS also coerced a link count off the wire; the driver answers it as an int.
    je = await voucher(session, tenant, 1, "999.997", on=date(2026, 3, 1))
    await voucher(session, tenant, 2, "0.004", on=date(2026, 3, 1))
    await transaction(session, tenant, "1000.004", date(2026, 3, 1), journal_entry_id=je)

    st = await status(session, tenant)

    assert (st["bank_transaction_total"], st["gl_1930_balance"], st["difference"], st["unmatched_gl_line_total"]) == (1000, 1000, 0, 0)

  # MOVED UPSTREAM
  async def test_leaves_a_sek_account_untouched_when_its_lines_carry_a_foreign_label(self, session: AsyncSession, tenant: Seeded) -> None:
    je = await entry(session, tenant, 1, bank_lines(-1150, currency="EUR", amount_in_currency=100), on=date(2026, 3, 5))
    await transaction(session, tenant, -1150, date(2026, 3, 5), journal_entry_id=je)

    st = await status(session, tenant)

    assert (st["currency"], st["gl_1930_period_movement"], st["difference"], st["is_reconciled"]) == ("SEK", -1150, 0, True)
    assert (st["unconvertible_gl_line_count"], st["not_reconcilable_reason"]) == (0, None)


# MOVED UPSTREAM
class TestALinkedPairThatStraddlesTheWindowEdge:
  """A support case: the first fiscal year starts 2026-07-30, a 25 000 kr deposit arrived 2026-07-17 and is linked to
  A6, dated inside the year. Filtered on the year, the verifikat counted and the deposit did not."""

  async def test_counts_a_bank_row_dated_before_the_window_in_the_window_of_the_verifikat_it_is_linked_to(self, session: AsyncSession, tenant: Seeded) -> None:
    e6 = await voucher(session, tenant, 6, 25000, on=date(2026, 8, 1))
    ea = await voucher(session, tenant, 7, -5000, on=date(2026, 8, 5))
    await transaction(session, tenant, -5000, date(2026, 8, 5), journal_entry_id=ea)
    await transaction(session, tenant, 25000, date(2026, 7, 17), journal_entry_id=e6)

    st = await status(session, tenant, "2026-07-30", "2027-06-30")

    assert (st["bank_transaction_total"], st["gl_1930_period_movement"], st["difference"]) == (20000, 20000, 0)
    assert (st["matched_count"], st["unmatched_transaction_count"], st["unexplained_difference"], st["is_reconciled"]) == (2, 0, 0, True)

  async def test_pulls_in_a_row_linked_only_through_transaction_voucher_links(self, session: AsyncSession, tenant: Seeded) -> None:
    e6 = await voucher(session, tenant, 6, 25000, on=date(2026, 8, 1))
    tj = await transaction(session, tenant, 25000, date(2026, 7, 17))
    await junction(session, tenant, tj, e6, 25000)

    st = await status(session, tenant, "2026-07-30", "2027-06-30")

    assert (st["bank_transaction_total"], st["difference"], st["matched_count"], st["unexplained_difference"], st["is_reconciled"]) == (25000, 0, 1, 0, True)

  async def test_leaves_a_bank_row_inside_the_window_out_when_its_verifikat_is_dated_before_the_window(self, session: AsyncSession, tenant: Seeded) -> None:
    # The mirror case: booked on the last day of the prior year, cleared the bank on the second day of this one.
    fp_2027 = await fiscal_year(session, tenant, 2027)
    last = await voucher(session, tenant, 1, -800, on=date(2027, 7, 29), fiscal_period_id=fp_2027)
    eb = await voucher(session, tenant, 2, -300, on=date(2027, 8, 10), fiscal_period_id=fp_2027)
    await transaction(session, tenant, -800, date(2027, 7, 31), journal_entry_id=last)
    await transaction(session, tenant, -300, date(2027, 8, 10), journal_entry_id=eb)

    st = await status(session, tenant, "2027-07-30")

    assert (st["bank_transaction_total"], st["bank_transaction_count"], st["difference"], st["matched_count"]) == (-300, 1, 0, 1)
    assert (st["unexplained_difference"], st["is_reconciled"]) == (0, True)

  async def test_still_drops_an_unlinked_row_dated_before_the_opening_balance_floor(self, session: AsyncSession, tenant: Seeded) -> None:
    # No caller window: the IB (2026-07-30) is the floor. The linked deposit follows its verifikat in.
    await ib(session, tenant, 1, 1000, on=date(2026, 7, 30))
    e6 = await voucher(session, tenant, 6, 25000, on=date(2026, 8, 1))
    await transaction(session, tenant, 25000, date(2026, 7, 17), journal_entry_id=e6)
    await transaction(session, tenant, 999, date(2026, 7, 10))

    st = await status(session, tenant)

    assert (st["gl_1930_opening_balance"], st["bank_transaction_total"], st["bank_transaction_count"], st["unmatched_transaction_count"]) == (1000, 25000, 1, 0)
    assert (st["difference"], st["unexplained_difference"], st["is_reconciled"]) == (0, 0, True)


# ── The unscoped-run diagnostic (#1290) ─────────────────────────────────────────────────────────────────────────────


async def two_accounts(session: AsyncSession, s: Seeded) -> tuple[UUID, UUID]:
  return await cash_account(session, s.company_id, "1930", is_primary=True), await cash_account(session, s.company_id, "1931")


class TestUnscopedCashAccountDiagnostic:
  # MOVED UPSTREAM
  async def test_selects_cash_account_id_on_the_transactions_read(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    # Drop cash_account_id from the select and the warning below can never fire again.
    statements = Statements(monkeypatch)

    await status(session, tenant)

    first = next(s for s in statements.sql if "FROM transactions" in s)
    assert first.startswith("SELECT id, date, amount, journal_entry_id, reconciliation_method, is_ignored, cash_account_id FROM transactions")

  async def test_warns_when_get_reconciliation_status_runs_unscoped_over_more_than_one_cash_account(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    a, b = await two_accounts(session, tenant)
    await transaction(session, tenant, 100, date(2026, 3, 5), cash_account_id=a)
    await transaction(session, tenant, 250, date(2026, 3, 5), cash_account_id=b)
    warnings = Warnings(monkeypatch)

    await status(session, tenant)

    assert len(warnings.calls) == 1
    message, (context,) = warnings.calls[0]
    assert message == "getReconciliationStatus ran unscoped across several cash accounts"
    assert {k: context[k] for k in ("companyId", "operation", "entityType")} == {
      "companyId": str(tenant.company_id),
      "operation": "getReconciliationStatus",
      "entityType": "cash_account",
    }
    assert context["details"] == {"accountNumber": "1930", "currency": "SEK", "distinctCashAccounts": 2}

  async def test_stays_silent_when_get_reconciliation_status_is_scoped_to_a_cash_account(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    a, b = await two_accounts(session, tenant)
    await transaction(session, tenant, 100, date(2026, 3, 5), cash_account_id=a)
    await transaction(session, tenant, 250, date(2026, 3, 5), cash_account_id=b)
    warnings = Warnings(monkeypatch)

    await status(session, tenant, None, None, "1930", "SEK", str(a), True)

    assert warnings.calls == []

  async def test_stays_silent_when_an_unscoped_run_sees_exactly_one_cash_account(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    a, _ = await two_accounts(session, tenant)
    await transaction(session, tenant, 100, date(2026, 3, 5), cash_account_id=a)
    await transaction(session, tenant, 250, date(2026, 3, 5), cash_account_id=a)
    warnings = Warnings(monkeypatch)

    await status(session, tenant)

    assert warnings.calls == []

  async def test_stays_silent_when_an_unscoped_run_sees_only_unassigned_rows(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The legacy single-account company without a cash_accounts row: the currency-only fallback is intended there.
    await transaction(session, tenant, 100, date(2026, 3, 5))
    await transaction(session, tenant, 250, date(2026, 3, 5))
    warnings = Warnings(monkeypatch)

    await status(session, tenant)

    assert warnings.calls == []

  async def test_warns_when_run_reconciliation_runs_unscoped_over_more_than_one_cash_account(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The WRITE path: pooling here can persist a wrong journal_entry_id.
    a, b = await two_accounts(session, tenant)
    await transaction(session, tenant, -100, date(2026, 3, 5), cash_account_id=a)
    await transaction(session, tenant, -100, date(2026, 3, 5), cash_account_id=b)
    warnings = Warnings(monkeypatch)

    await bank.run_reconciliation(session, tenant.company_id, tenant.user_id)

    assert len(warnings.calls) == 1
    message, (context,) = warnings.calls[0]
    assert message == "runReconciliation ran unscoped across several cash accounts"
    assert (context["companyId"], context["operation"], context["entityType"]) == (str(tenant.company_id), "runReconciliation", "cash_account")
    assert context["details"] == {"accountNumber": "1930", "currency": "SEK", "distinctCashAccounts": 2}

  async def test_stays_silent_when_run_reconciliation_is_scoped_to_a_cash_account(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    a, b = await two_accounts(session, tenant)
    await transaction(session, tenant, -100, date(2026, 3, 5), cash_account_id=a)
    await transaction(session, tenant, -100, date(2026, 3, 5), cash_account_id=b)
    warnings = Warnings(monkeypatch)

    await bank.run_reconciliation(session, tenant.company_id, tenant.user_id, cash_account_id=str(a), include_unassigned=True)

    assert warnings.calls == []


# ── fetchJunctionLinkMap ────────────────────────────────────────────────────────────────────────────────────────────


class TestFetchJunctionLinkMap:
  # Gone at the pin, with the function.
  async def test_lists_bank_line_anchors_before_supplementary_ones_deduplicated(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    tx = await transaction(session, tenant, -1000, D)
    residual = await voucher(session, tenant, 1, -5)
    main = await voucher(session, tenant, 2, -995)
    await junction(session, tenant, tx, residual, -5, role="other")
    await junction(session, tenant, tx, main, -995)
    # (transaction_id, journal_entry_id) is UNIQUE: the TS's repeated bank_line row is added to the read's answer.
    patch_rows(monkeypatch, "FROM transaction_voucher_links", lambda rows: [*rows, *(r for r in rows if r["role"] == "bank_line")])

    out = await bank.fetch_junction_link_map(session, tenant.company_id, [str(tx)])

    assert out[str(tx)] == [str(main), str(residual)]

  async def test_raises_when_a_later_chunk_fails_instead_of_answering_with_a_partial_map(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # 151 ids: two chunks of 150. The first answers, the second fails.
    tx = await transaction(session, tenant, -1000, D)
    je = await voucher(session, tenant, 1, -1000)
    await junction(session, tenant, tx, je, -1000)
    ids = [str(tx), *(str(uuid4()) for _ in range(150))]
    calls = {"n": 0}
    real = db.rows

    async def rows(session: AsyncSession, sql: str, params: Any = None) -> list[dict[str, Any]]:
      calls["n"] += 1
      if calls["n"] == 2:
        await raise_db_error(session, "boom")
      return await real(session, sql, params)

    monkeypatch.setattr(bank.db, "rows", rows)

    with pytest.raises(RuntimeError, match="^Kunde inte hämta verifikatkopplingar: .*boom"):
      await bank.fetch_junction_link_map(session, tenant.company_id, ids)
