"""src/lib/reconciliation/__tests__/bank-reconciliation.test.ts, part 2: the database-backed suites (runReconciliation,
manualLink, linkTransactionToVouchers, unlinkReconciliation, getReconciliationStatus, the unscoped cash-account
diagnostic, fetchJunctionLinkMap). Part 1 (the pure functions) is test_bank_reconciliation.py.

Accounted queued each PostgREST answer; here every scenario is real rows: verifikat with their bank lines (reversed,
storno and correction chains built as correctEntry leaves them), transactions, cash accounts and junction anchors.
Where the TS asserted builder calls (an update payload, an `is` filter, an insert's rows), the test asserts the row
state the call produced. The other modules' stubbed helpers run their TS bodies (fakes.install_fakes); the #1643
sibling scans answer the {own, siblings} describeCashAccountSiblings computes from the TS fixture's rows and
connection statuses.

Three kinds of TS fixture the database cannot hold are produced at the read instead:
- a concurrent writer between the read and the optimistic-lock write (`ConcurrentWriter`: a real UPDATE that links
  the row just before the guarded statement runs);
- a failing statement (`fail_attempt`, `raise_db_error`: a real database error);
- an ignored row that still carries a journal_entry_id, and duplicate junction rows (`patch_rows`: the read's answer),
  which transactions_is_ignored_no_journal_entry and transaction_voucher_links_tx_je_unique forbid.
"""

from collections.abc import Awaitable, Callable
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.events.bus import event_bus
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import db
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.reconciliation.fakes import MatchLog, install_fakes
from api.tests.reconciliation.rows import L, bank_lines, cash_account, entry, fiscal_year, invoice, junction, raise_db_error, reverse, transaction, tx_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

D = date(2026, 6, 15)


@pytest.fixture
def match_log(monkeypatch: pytest.MonkeyPatch) -> MatchLog:
  return install_fakes(monkeypatch)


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


# ── runReconciliation: batch matching ───────────────────────────────────────────────────────────────────────────────


class TestRunReconciliation:
  async def test_returns_empty_matches_when_no_unmatched_transactions_exist(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    result = await bank.run_reconciliation(session, tenant.company_id, tenant.user_id)
    assert (result.matches, result.applied) == ([], 0)

  async def test_dry_run_returns_matches_without_applying(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    await voucher(session, tenant, 1, 1000)
    tx = await transaction(session, tenant, 1000, D)

    result = await bank.run_reconciliation(session, tenant.company_id, tenant.user_id, dry_run=True)

    assert [m.method for m in result.matches] == ["auto_exact"]
    assert result.applied == 0
    assert (await tx_row(session, tx))["journal_entry_id"] is None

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


# ── manualLink ──────────────────────────────────────────────────────────────────────────────────────────────────────

IBAN = "SE4550000000058398257466"


def sibling(cash_id: UUID, ledger: str, *, live: bool, released: bool) -> dict[str, Any]:
  return {"id": str(cash_id), "ledger_account": ledger, "currency": "SEK", "live": live, "released": released}


async def link(session: AsyncSession, s: Seeded, tx: UUID | str, je: UUID | str, account: str = "1930") -> dict[str, Any]:
  return await bank.manual_link(session, s.company_id, str(tx), str(je), s.user_id, account)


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

  async def test_allows_n_to_1_and_does_not_reject_when_the_verifikat_already_has_a_linked_transaction(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    # Several bank transactions may settle one verifikat (a salary run paid in several transfers).
    je = await voucher(session, tenant, 1, 1000)
    await transaction(session, tenant, 600, D, journal_entry_id=je)
    tx2 = await transaction(session, tenant, 400, D)

    assert (await link(session, tenant, tx2, je))["success"] is True


# ── linkTransactionToVouchers: ONE bank row over SEVERAL verifikat (1:N, #1553) ─────────────────────────────────────


class Split:
  """Two utlägg verifikat, each crediting 1930: -500 (A-11) and -300 (A-12), and a free -800 row."""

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


def both(sp: Split) -> list[dict[str, Any]]:
  return [{"journal_entry_id": str(sp.e1)}, {"journal_entry_id": str(sp.e2)}]


class TestLinkTransactionToVouchers:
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

  async def test_refuses_a_slice_with_the_wrong_sign_for_the_verifikats_bank_line(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    sp = await split_setup(session, tenant)

    result = await split(session, tenant, sp, [{"journal_entry_id": str(sp.e1), "amount": 500}, {"journal_entry_id": str(sp.e2), "amount": -1300}])

    assert (result["success"], result["error"]) == (False, "Beloppet för verifikat A-11 har fel riktning: verifikatet bokför -500 på 1930.")

  async def test_refuses_a_slice_larger_than_the_verifikats_bank_line(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    sp = await split_setup(session, tenant, amount=-1000)

    result = await split(session, tenant, sp, [{"journal_entry_id": str(sp.e1), "amount": -700}, {"journal_entry_id": str(sp.e2), "amount": -300}])

    assert (result["success"], result["error"]) == (False, "Beloppet för verifikat A-11 (-700) är större än verifikatets rad på 1930 (-500).")

  async def test_refuses_a_zero_slice(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    sp = await split_setup(session, tenant)

    result = await split(session, tenant, sp, [{"journal_entry_id": str(sp.e1), "amount": 0}, {"journal_entry_id": str(sp.e2), "amount": -800}])

    assert (result["success"], result["error"]) == (False, "Beloppet för verifikat A-11 får inte vara 0.")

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

    # Payment row (match-invoice / match-batch).
    paid_tx = await transaction(session, tenant, -800, D)
    inv = await invoice(session, tenant)
    await session.execute(
      text("INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, transaction_id) VALUES (:u, :c, :i, :d, 800, :t)"),
      {"u": tenant.user_id, "c": tenant.company_id, "i": inv, "d": D, "t": paid_tx},
    )
    r = await bank.link_transaction_to_vouchers(session, tenant.company_id, str(paid_tx), both(sp), tenant.user_id)
    assert (r["error"], r["code"]) == ("Transaktionen är redan matchad mot en faktura.", "TRANSACTION_ALREADY_LINKED")

    # Ignored.
    ignored_tx = await transaction(session, tenant, -800, D, is_ignored=True)
    r = await bank.link_transaction_to_vouchers(session, tenant.company_id, str(ignored_tx), both(sp), tenant.user_id)
    assert (r["error"], r["code"]) == ("Transaktionen är ignorerad. Återställ den innan du kopplar.", "TRANSACTION_IGNORED")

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

  async def test_refuses_a_verifikat_that_is_not_posted_reversed_outside_the_company_or_without_a_line_on_the_account(
    self, session: AsyncSession, tenant: Seeded, match_log: MatchLog
  ) -> None:
    sp = await split_setup(session, tenant, e2_status="draft")
    r = await split(session, tenant, sp, both(sp))
    assert (r["error"], r["code"]) == ("Verifikat A-12 är inte bokförd ännu.", "ENTRY_NOT_POSTED")

  async def test_refuses_a_reversed_verifikat_by_its_code(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    sp = await split_setup(session, tenant, e2_status="reversed")
    r = await split(session, tenant, sp, both(sp))
    assert (r["error"], r["code"]) == ("Verifikat A-12 är makulerat och kan inte kopplas.", "ENTRY_REVERSED")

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

  async def test_refuses_a_verifikat_without_a_line_on_the_account(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # E2 books nothing on 1930 (its bank line is on 1940).
    sp = await split_setup(session, tenant, e2_account="1940")
    r = await split(session, tenant, sp, both(sp))
    assert (r["error"], r["code"]) == ("Verifikat A-12 saknar rad på 1930", "NOT_SETTLED")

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


# ── unlinkReconciliation ────────────────────────────────────────────────────────────────────────────────────────────


class TestUnlinkReconciliation:
  async def test_rejects_when_transaction_has_no_reconciliation_method(self, session: AsyncSession, tenant: Seeded, match_log: MatchLog) -> None:
    # A categorization-created entry.
    je = await voucher(session, tenant, 1, 1000)
    tx = await transaction(session, tenant, 1000, D, journal_entry_id=je, reconciliation_method=None)

    result = await bank.unlink_reconciliation(session, tenant.company_id, str(tx), tenant.user_id)

    assert result["success"] is False
    assert "Cannot unlink" in result["error"]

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


class TestGetReconciliationStatus:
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
    assert (st["is_reconciled"], st["unmatched_transaction_count"]) == (False, 1)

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

  async def test_splits_ib_from_period_movement_via_the_entrys_source_type(self, session: AsyncSession, tenant: Seeded) -> None:
    await ib(session, tenant, 1, 1000)
    await voucher(session, tenant, 2, 200, on=date(2026, 3, 1))

    st = await status(session, tenant)

    assert (st["gl_1930_opening_balance"], st["gl_1930_period_movement"]) == (1000, 200)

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

  async def test_reports_no_residual_on_a_foreign_account_whose_candidate_lines_carry_no_fx_amount(self, session: AsyncSession, tenant: Seeded) -> None:
    # The candidate read projects neither currency nor amount_in_currency: its lines cannot be expressed in EUR.
    await entry(session, tenant, 8, bank_lines(1150, "1932", currency="EUR", amount_in_currency=100), on=date(2026, 3, 1), description="EU-faktura")
    await transaction(session, tenant, 100, date(2026, 3, 1), currency="EUR")

    st = await status(session, tenant, None, None, "1932", "EUR")

    # Never 0: that would assert the vouchers net to nothing. The count still works.
    assert (st["unmatched_gl_line_total"], st["unexplained_difference"], st["unmatched_gl_line_count"]) == (None, None, 1)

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

  async def test_leaves_a_sek_account_untouched_when_its_lines_carry_a_foreign_label(self, session: AsyncSession, tenant: Seeded) -> None:
    je = await entry(session, tenant, 1, bank_lines(-1150, currency="EUR", amount_in_currency=100), on=date(2026, 3, 5))
    await transaction(session, tenant, -1150, date(2026, 3, 5), journal_entry_id=je)

    st = await status(session, tenant)

    assert (st["currency"], st["gl_1930_period_movement"], st["difference"], st["is_reconciled"]) == ("SEK", -1150, 0, True)
    assert (st["unconvertible_gl_line_count"], st["not_reconcilable_reason"]) == (0, None)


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
