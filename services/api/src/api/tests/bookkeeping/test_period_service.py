"""src/lib/core/bookkeeping/__tests__/period-service.test.ts, against the database (the createNextPeriod and chain-
healing cases are in test_create_next_period.py).

The TS queued one PostgREST result per query; here the periods, verifikat, bank transactions and anchors are real
rows, and a refused query is a DBAPIError raised at the session for the statement that reads the named table.

The unbooked-transaction guard counts through banking's countUnbookedBankTransactions (a PortStub until banking
lands). While it is one, `count_unbooked` below stands in: a SQL reading of src/lib/transactions/unbooked.ts (the
untriaged head count, the business candidates with no journal_entry_id, minus those anchored through a voucher link
or a payment allocation of the same company). It is swapped in only while the stub raises, so the cases run the real
port once banking lands. The two cases about PostgREST's 1000-row page cap keep their counts (1500 rows, 1100 of
1200 rows); their assertions on the `.range()` pages have no counterpart, the count being one SELECT.
"""

import inspect
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import period_service
from api.bookkeeping.period_service import (
  PeriodServiceError,
  PeriodStatusForDate,
  close_period,
  find_next_period,
  lock_period,
  mark_period_closed_externally,
  reopen_externally_closed_period,
  resolve_period_status_for_date,
  unlock_period,
)
from api.common.errors import get_structured_error
from api.tests.bookkeeping.engine_api05 import record_events
from api.tests.fixtures.pg import Line, Seeded, insert_company, insert_company_member, insert_fiscal_period, insert_lines, insert_user
from api.tests.port_manifest import behind_pin
from api.transactions import service as banking
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


# ── banking's counter, while it is a stub ───────────────────────────────────────────────────────────────────────


async def count_unbooked(session: AsyncSession, company_id: Any, *, from_date: str | None = None, to_date: str | None = None) -> dict[str, int]:
  """countUnbookedBankTransactions (src/lib/transactions/unbooked.ts) as SQL: raises on any query failure."""
  params = {"c": str(company_id), "f": from_date, "t": to_date}
  in_range = (
    " AND (CAST(:f AS text) IS NULL OR date >= CAST(CAST(:f AS text) AS date))" + " AND (CAST(:t AS text) IS NULL OR date <= CAST(CAST(:t AS text) AS date))"
  )
  untriaged = (
    await session.execute(text("SELECT count(*) FROM transactions WHERE company_id = :c AND is_business IS NULL AND is_ignored = false" + in_range), params)
  ).scalar_one()
  candidates = [
    str(r[0])
    for r in await session.execute(
      text(
        "SELECT id FROM transactions WHERE company_id = :c AND is_business = true AND is_ignored = false AND journal_entry_id IS NULL"
        + in_range
        + " ORDER BY id"
      ),
      params,
    )
  ]
  if not candidates:
    return {"total": untriaged, "untriaged": untriaged, "business_unbooked": 0}
  anchored: set[str] = set()
  for table in ("transaction_voucher_links", "invoice_payments", "supplier_invoice_payments"):
    for (transaction_id,) in await session.execute(
      text(f"SELECT transaction_id FROM {table} WHERE company_id = :c AND transaction_id = ANY(CAST(:ids AS uuid[]))"),
      {"c": str(company_id), "ids": candidates},
    ):
      if transaction_id:
        anchored.add(str(transaction_id))
  business_unbooked = len([i for i in candidates if i not in anchored])
  return {"total": untriaged + business_unbooked, "untriaged": untriaged, "business_unbooked": business_unbooked}


@pytest.fixture(autouse=True)
def _banking(monkeypatch: pytest.MonkeyPatch) -> None:
  if "raise PortStub(" in inspect.getsource(banking.count_unbooked_bank_transactions):
    monkeypatch.setattr(banking, "count_unbooked_bank_transactions", count_unbooked)


# ── fixtures ─────────────────────────────────────────────────────────────────────────────────────────────────────


async def replica(session: AsyncSession, sql: str, params: dict[str, Any] | None = None) -> None:
  """A write with the triggers and FKs off: these cases are about the service, not the period triggers."""
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(text(sql), params or {})
  await session.execute(text("SET LOCAL session_replication_role = origin"))


async def company(session: AsyncSession, start: str = "2026-01-01", end: str = "2026-12-31") -> Seeded:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  return Seeded(user_id, company_id, await period(session, (user_id, company_id), start, end))


async def period(session: AsyncSession, s: Seeded | tuple[UUID, UUID], start: str, end: str, **columns: Any) -> UUID:
  user_id, company_id = (s.user_id, s.company_id) if isinstance(s, Seeded) else s
  period_id = await insert_fiscal_period(
    session, user_id, company_id, period_start=date.fromisoformat(start), period_end=date.fromisoformat(end), name=f"FY {start[:4]}"
  )
  if columns:
    await set_period(session, period_id, **columns)
  return period_id


async def set_period(session: AsyncSession, period_id: UUID, **columns: Any) -> None:
  sets = ", ".join(f"{name} = :{name}" for name in columns)
  await replica(session, f"UPDATE fiscal_periods SET {sets} WHERE id = :id", {**columns, "id": period_id})


async def row(session: AsyncSession, period_id: UUID) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT * FROM fiscal_periods WHERE id = :id"), {"id": period_id})).mappings().one())


_number = iter(range(1, 10**6))


async def journal_entry(session: AsyncSession, s: Seeded, *, entry_date: str, source_type: str = "manual", lines: tuple[Line, ...] = ()) -> UUID:
  entry_id = uuid4()
  await replica(
    session,
    """
      INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status)
      VALUES (:id, :u, :c, :fp, :n, 'A', :d, 'Test', :st, 'posted')
    """,
    {"id": entry_id, "u": s.user_id, "c": s.company_id, "fp": s.fiscal_period_id, "n": next(_number), "d": date.fromisoformat(entry_date), "st": source_type},
  )
  if lines:
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    await insert_lines(session, entry_id, lines)
    await session.execute(text("SET LOCAL session_replication_role = origin"))
  return entry_id


async def tx(
  session: AsyncSession, s: Seeded, *, day: str = "2026-03-15", is_business: bool | None = None, is_ignored: bool = False, journal_entry_id: UUID | None = None
) -> UUID:
  transaction_id = uuid4()
  await replica(
    session,
    """
      INSERT INTO transactions (id, company_id, user_id, currency, amount, date, description, is_business, is_ignored, journal_entry_id, category)
      VALUES (:id, :c, :u, 'SEK', -100, :d, 'Test tx', :b, :i, :je, 'uncategorized')
    """,
    {"id": transaction_id, "c": s.company_id, "u": s.user_id, "d": date.fromisoformat(day), "b": is_business, "i": is_ignored, "je": journal_entry_id},
  )
  return transaction_id


async def many_business_unbooked(session: AsyncSession, s: Seeded, count: int) -> list[UUID]:
  rows = await session.execute(
    text("""
      INSERT INTO transactions (company_id, user_id, currency, amount, date, description, is_business, is_ignored, category)
      SELECT :c, :u, 'SEK', -100, DATE '2026-03-15', 'Test tx', true, false, 'uncategorized' FROM generate_series(1, :n)
      RETURNING id
    """),
    {"c": s.company_id, "u": s.user_id, "n": count},
  )
  return sorted(r[0] for r in rows)


async def anchor(session: AsyncSession, s: Seeded, table: str, transaction_id: UUID, company_id: UUID | None = None) -> None:
  """A voucher link or a payment allocation: the anchors that keep transactions.journal_entry_id NULL."""
  params = {"u": s.user_id, "c": company_id or s.company_id, "t": transaction_id, "je": uuid4(), "x": uuid4()}
  if table == "transaction_voucher_links":
    sql = "INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount) VALUES (:u, :c, :t, :je, 100)"
  elif table == "invoice_payments":
    sql = (
      "INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, journal_entry_id, transaction_id)"
      + " VALUES (:u, :c, :x, DATE '2026-03-15', 100, :je, :t)"
    )
  else:
    sql = (
      "INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, journal_entry_id, transaction_id)"
      + " VALUES (:u, :c, :x, DATE '2026-03-15', 100, :je, :t)"
    )
  await replica(session, sql, params)


def refuse(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, needle: str, message: str = "connection reset", *, skip: int = 0) -> None:
  """Fail every statement whose SQL contains `needle` (after letting `skip` of them through) as PostgREST failed."""
  real = session.execute
  seen = [0]

  async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
    if needle in str(statement):
      seen[0] += 1
      if seen[0] > skip:
        raise DBAPIError(str(statement), {}, Exception(message))
    return await real(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", execute)


async def refused(call: Callable[[], Any]) -> PeriodServiceError:
  with pytest.raises(PeriodServiceError) as raised:
    await call()
  return raised.value


# ── lockPeriod ─────────────────────────────────────────────────────────────────────────────────────────────────


class TestLockPeriod:
  async def test_sets_locked_at_and_emits_period_locked(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await company(session)
    emitted = record_events(monkeypatch)
    result = await lock_period(session, s.company_id, s.user_id, s.fiscal_period_id)
    assert result["locked_at"]
    assert (await row(session, s.fiscal_period_id))["locked_at"] is not None
    assert len(emitted.of("period.locked")) == 1

  async def test_rejects_already_locked_period(self, session: AsyncSession) -> None:
    s = await company(session)
    await set_period(session, s.fiscal_period_id, locked_at=date(2024, 6, 1))
    err = await refused(lambda: lock_period(session, s.company_id, s.user_id, s.fiscal_period_id))
    assert "already locked" in str(err)


class TestLockPeriodUnbookedTransactionGuard:
  async def lock(self, session: AsyncSession, s: Seeded) -> Any:
    return await lock_period(session, s.company_id, s.user_id, s.fiscal_period_id)

  async def test_refuses_to_lock_a_period_that_still_holds_untriaged_bank_transactions(self, session: AsyncSession) -> None:
    s = await company(session)
    # Not yet triaged: is_business IS NULL, not ignored.
    for day in ("2026-03-15", "2026-07-01", "2026-11-30"):
      await tx(session, s, day=day)
    err = await refused(lambda: self.lock(session, s))
    assert "3 banktransaktion(er)" in str(err)
    assert "3 ej hanterade" in str(err)

  async def test_refuses_to_lock_when_a_transaction_is_triaged_as_a_business_event_but_has_no_verifikat(self, session: AsyncSession) -> None:
    # The stronger BFL 5 kap 2 § case: the user has already confirmed this is the company's affärshändelse.
    s = await company(session)
    await tx(session, s, is_business=True)
    await tx(session, s, is_business=True, day="2026-09-09")
    err = await refused(lambda: self.lock(session, s))
    assert "2 banktransaktion(er)" in str(err)
    assert "2 markerade som affärshändelse men utan verifikat" in str(err)

  async def test_breaks_the_count_down_per_reason_when_both_kinds_are_present(self, session: AsyncSession) -> None:
    s = await company(session)
    await tx(session, s)
    await tx(session, s)
    await tx(session, s, is_business=True)
    message = str(await refused(lambda: self.lock(session, s)))
    assert "3 banktransaktion(er)" in message
    assert "2 ej hanterade" in message
    assert "1 markerade som affärshändelse men utan verifikat" in message

  async def test_ignores_untriaged_transactions_dated_outside_the_period(self, session: AsyncSession) -> None:
    s = await company(session)
    await tx(session, s, day="2025-12-31")
    await tx(session, s, day="2027-01-01")
    await tx(session, s, day="2025-06-01", is_business=True)
    assert (await self.lock(session, s))["locked_at"]

  async def test_locks_a_period_whose_transactions_are_all_explicitly_marked_private(self, session: AsyncSession) -> None:
    # is_business = false is privat uttag: neither leg of the guard counts it, with or without a journal entry.
    s = await company(session)
    await tx(session, s, is_business=False, journal_entry_id=uuid4())
    await tx(session, s, is_business=False)
    assert (await self.lock(session, s))["locked_at"]

  async def test_locks_a_clean_period_booked_private_and_ignored_rows_do_not_block(self, session: AsyncSession) -> None:
    s = await company(session)
    # Booked the 1:1 way.
    await tx(session, s, is_business=True, journal_entry_id=uuid4())
    # Bulk-booked through a voucher link, and multi-allocated across customer and supplier invoices: journal_entry_id
    # stays NULL on all three.
    for table in ("transaction_voucher_links", "invoice_payments", "supplier_invoice_payments"):
      await anchor(session, s, table, await tx(session, s, is_business=True))
    # Triaged as private, and explicitly suppressed.
    await tx(session, s, is_business=False, journal_entry_id=uuid4())
    await tx(session, s, is_ignored=True)
    assert (await self.lock(session, s))["locked_at"]

  async def test_counts_every_business_unbooked_candidate_past_the_postgrest_page_cap(self, session: AsyncSession) -> None:
    # Bulk-booked transactions keep journal_entry_id NULL, so more than 1000 candidates is realistic.
    s = await company(session)
    await many_business_unbooked(session, s, 1500)
    err = await refused(lambda: self.lock(session, s))
    assert "1500 banktransaktion(er)" in str(err)
    assert "1500 markerade som affärshändelse men utan verifikat" in str(err)

  async def test_anchored_rows_beyond_the_first_page_still_reduce_the_blocking_count(self, session: AsyncSession) -> None:
    # 1200 candidates, the last 100 by id bulk-booked through voucher links: 1100 genuinely unbooked rows block.
    s = await company(session)
    rows = await many_business_unbooked(session, s, 1200)
    for transaction_id in rows[1100:]:
      await anchor(session, s, "transaction_voucher_links", transaction_id)
    err = await refused(lambda: self.lock(session, s))
    assert "1100 banktransaktion(er)" in str(err)
    assert "1100 markerade som affärshändelse men utan verifikat" in str(err)

  async def test_an_anchor_row_belonging_to_another_company_does_not_anchor_this_company_transaction(self, session: AsyncSession) -> None:
    s = await company(session)
    other = await company(session)
    business = await tx(session, s, is_business=True)
    for table in ("transaction_voucher_links", "invoice_payments", "supplier_invoice_payments"):
      await anchor(session, s, table, business, company_id=other.company_id)
    err = await refused(lambda: self.lock(session, s))
    assert "1 banktransaktion(er)" in str(err)
    assert "1 markerade som affärshändelse men utan verifikat" in str(err)

  async def test_regression_the_old_journal_entry_id_is_null_and_is_business_guard_let_untriaged_rows_through(self, session: AsyncSession) -> None:
    s = await company(session)
    for _ in range(3):
      await tx(session, s)
    # The old predicate matches none of them: triage is what sets is_business.
    old_dead_guard = await session.execute(
      text("SELECT count(*) FROM transactions WHERE company_id = :c AND journal_entry_id IS NULL AND is_business = true"), {"c": s.company_id}
    )
    assert old_dead_guard.scalar_one() == 0
    # The guard as it stands now does catch them.
    assert "saknar bokföring" in str(await refused(lambda: self.lock(session, s)))

  async def test_refuses_to_lock_when_the_untriaged_count_query_errors(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # Rather than waving the lock through.
    s = await company(session)
    refuse(monkeypatch, session, "FROM transactions")
    assert "Kunde inte kontrollera obokförda banktransaktioner" in str(await refused(lambda: self.lock(session, s)))

  async def test_refuses_to_lock_when_an_anchor_lookup_errors(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # A half-run guard is no guard.
    s = await company(session)
    await tx(session, s, is_business=True)
    refuse(monkeypatch, session, "FROM transaction_voucher_links", "statement timeout")
    assert "Kunde inte kontrollera obokförda banktransaktioner" in str(await refused(lambda: self.lock(session, s)))

  async def test_the_infra_failure_message_is_not_mapped_to_the_unbooked_transactions_code(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # An unreachable DB must not send an agent off remediating transactions.
    s = await company(session)
    refuse(monkeypatch, session, "FROM transactions")
    err = await refused(lambda: self.lock(session, s))
    assert "saknar bokföring" not in str(err)
    assert get_structured_error(err).code != "PERIOD_HAS_UNBOOKED_TRANSACTIONS"

  @behind_pin(
    "files",
    "src/lib/core/bookkeeping/period-service.ts",
    "the pin's classifyError no longer infers PERIOD_HAS_UNBOOKED_TRANSACTIONS from the sentence; the pin's lockPeriod throws it coded",
  )
  @pytest.mark.parametrize("business", [False, True], ids=["untriaged only", "business-unbooked only"])
  async def test_throws_a_message_both_error_mappers_still_recognise(self, session: AsyncSession, business: bool) -> None:
    # The untriaged-only case is the trap: its breakdown never says "affärstransaktion", so inferCode's regex has to
    # be satisfied by the fixed part of the sentence.
    s = await company(session)
    for _ in range(2):
      await tx(session, s, is_business=True if business else None)
    message = str(await refused(lambda: self.lock(session, s)))
    # Both lock routes: substring match -> PERIOD_HAS_UNBOOKED_TRANSACTIONS (400).
    assert "saknar bokföring" in message
    # MCP/agent surfaces: inferCode().
    assert get_structured_error(PeriodServiceError(message)).code == "PERIOD_HAS_UNBOOKED_TRANSACTIONS"
    # Actionable: how many, why, and where to go.
    assert "2 banktransaktion(er)" in message
    assert "Transaktioner" in message


class TestLockPeriodUnfinishedSieImport:
  """sie-import-hold.ts through the head lockPeriod: the pre-check on the row read, and the database guard's refusal
  (guard_sie_period_hold) answered the same way for a hold taken between the read and the update."""

  async def hold(self, session: AsyncSession, s: Seeded) -> UUID:
    import_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO sie_imports (id, user_id, company_id, filename, file_hash, sie_type, fiscal_period_id, status, transactions_count)
        VALUES (:id, :u, :c, 'test.se', :hash, 4, :fp, 'failed', 0)
      """),
      {"id": import_id, "u": s.user_id, "c": s.company_id, "hash": uuid4().hex, "fp": s.fiscal_period_id},
    )
    await session.execute(text("UPDATE fiscal_periods SET import_hold = :i WHERE id = :p"), {"i": import_id, "p": s.fiscal_period_id})
    return import_id

  async def test_refuses_with_the_code_and_the_import_to_look_at_before_writing(self, session: AsyncSession) -> None:
    s = await company(session)
    import_id = await self.hold(session, s)
    with pytest.raises(Exception) as raised:
      await lock_period(session, s.company_id, s.user_id, s.fiscal_period_id)
    assert getattr(raised.value, "code", None) == "PERIOD_HAS_UNFINISHED_SIE_IMPORT"
    assert raised.value.remediation["args"] == {"import_id": str(import_id)}  # type: ignore[attr-defined]
    assert "SIE-import" in str(raised.value)
    assert (await row(session, s.fiscal_period_id))["locked_at"] is None

  async def test_answers_the_database_guards_refusal_the_same_way(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # The hold was taken after the row was read: the pre-check passes, the guard refuses the update.
    monkeypatch.setattr(period_service, "assert_no_unfinished_sie_import", lambda *_: None)
    s = await company(session)
    await self.hold(session, s)
    with pytest.raises(Exception) as raised:
      await lock_period(session, s.company_id, s.user_id, s.fiscal_period_id)
    assert getattr(raised.value, "code", None) == "PERIOD_HAS_UNFINISHED_SIE_IMPORT"
    assert "args" not in raised.value.remediation  # type: ignore[attr-defined]


# ── resolvePeriodStatusForDate: the shared lock helper must fail CLOSED ─────────────────────────────────────────


async def lock_through(session: AsyncSession, s: Seeded, day: str | None) -> None:
  await session.execute(
    text("INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, :d)"),
    {"c": s.company_id, "u": s.user_id, "d": date.fromisoformat(day) if day else None},
  )


class TestResolvePeriodStatusForDate:
  async def test_reports_a_verified_open_period(self, session: AsyncSession) -> None:
    s = await company(session)
    await lock_through(session, s, None)
    assert await resolve_period_status_for_date(session, s.company_id, "2026-03-01") == PeriodStatusForDate(
      period_id=str(s.fiscal_period_id), status="open", lock_date=None
    )

  async def test_keeps_no_covering_period_distinguishable(self, session: AsyncSession) -> None:
    # Open with a null period_id and no failure flag.
    s = await company(session, "2025-01-01", "2025-12-31")
    await lock_through(session, s, None)
    status = await resolve_period_status_for_date(session, s.company_id, "2026-03-01")
    assert status.status == "open"
    assert status.period_id is None
    assert status.lookup_failed is None

  async def test_fails_closed_when_the_company_settings_lookup_errors(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await company(session)
    refuse(monkeypatch, session, "FROM company_settings", "PGRST301 JWT expired")
    status = await resolve_period_status_for_date(session, s.company_id, "2026-03-01")
    assert status.status != "open"
    assert status == PeriodStatusForDate(period_id=None, status="locked", lock_date=None, lookup_failed=True)

  async def test_fails_closed_when_the_fiscal_periods_lookup_errors(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # e.g. two overlapping periods cover the date (`.maybeSingle()` errors); the exclusion constraint keeps those out
    # of the database, so the lookup is refused instead.
    s = await company(session)
    await lock_through(session, s, None)
    refuse(monkeypatch, session, "FROM fiscal_periods", "JSON object requested, multiple rows returned")
    status = await resolve_period_status_for_date(session, s.company_id, "2026-03-01")
    assert status.status != "open"
    assert status.lookup_failed is True
    assert status.period_id is None

  async def test_still_resolves_the_company_lock_date_layer_without_touching_the_period_lookup_verdict(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await company(session)
    await lock_through(session, s, "2026-06-30")
    # The refinement lookup fails: the verdict is already locked, so this is non-fatal.
    refuse(monkeypatch, session, "FROM fiscal_periods", "timeout")
    status = await resolve_period_status_for_date(session, s.company_id, "2026-03-01")
    assert status.status == "locked"
    assert status.lock_date == "2026-06-30"
    assert status.lookup_failed is None

  async def test_reports_closed_and_locked_periods_unchanged(self, session: AsyncSession) -> None:
    s = await company(session)
    await lock_through(session, s, None)
    await set_period(session, s.fiscal_period_id, is_closed=True)
    assert await resolve_period_status_for_date(session, s.company_id, "2026-03-01") == PeriodStatusForDate(
      period_id=str(s.fiscal_period_id), status="closed", lock_date=None
    )

    t = await company(session)
    await lock_through(session, t, None)
    await set_period(session, t.fiscal_period_id, locked_at=datetime(2026, 1, 31, tzinfo=UTC))
    status = await resolve_period_status_for_date(session, t.company_id, "2026-03-01")
    assert (status.period_id, status.status, status.lookup_failed) == (str(t.fiscal_period_id), "locked", None)
    assert status.lock_date is not None and status.lock_date.startswith("2026-01-31T00:00:00")


# ── closePeriod ────────────────────────────────────────────────────────────────────────────────────────────────


class TestClosePeriod:
  async def test_requires_period_is_locked_and_has_closing_entry_id(self, session: AsyncSession) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    await set_period(session, s.fiscal_period_id, locked_at=date(2024, 12, 31), closing_entry_id=await journal_entry(session, s, entry_date="2024-12-31"))
    result = await close_period(session, s.company_id, s.user_id, s.fiscal_period_id)
    assert result["is_closed"] is True

  async def test_rejects_if_not_locked(self, session: AsyncSession) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    await set_period(session, s.fiscal_period_id, closing_entry_id=uuid4())
    assert "must be locked" in str(await refused(lambda: close_period(session, s.company_id, s.user_id, s.fiscal_period_id)))

  async def test_rejects_if_no_closing_entry_id(self, session: AsyncSession) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    await set_period(session, s.fiscal_period_id, locked_at=date(2024, 12, 31))
    assert "Year-end closing must be executed" in str(await refused(lambda: close_period(session, s.company_id, s.user_id, s.fiscal_period_id)))


# ── markPeriodClosedExternally ─────────────────────────────────────────────────────────────────────────────────


BALANCE_SHEET_ONLY = (Line("1930", debit_amount=25000), Line("2081", credit_amount=25000))
WITH_RESULT_ACCOUNTS = (Line("1930", debit_amount=1000), Line("3001", credit_amount=1000))


class TestMarkPeriodClosedExternally:
  async def mark(self, session: AsyncSession, s: Seeded) -> Any:
    return await mark_period_closed_externally(session, s.company_id, s.user_id, s.fiscal_period_id)

  async def test_closes_locks_and_stamps_closed_externally_without_a_closing_entry(self, session: AsyncSession) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    for _ in range(3):
      await journal_entry(session, s, entry_date="2024-06-01", source_type="import")
    result = await self.mark(session, s)
    assert result["is_closed"] is True
    assert result["closed_externally"] is True
    assert result["locked_at"]

  async def test_allows_an_empty_period(self, session: AsyncSession) -> None:
    # Year closed elsewhere, never imported.
    s = await company(session, "2024-01-01", "2024-12-31")
    assert (await self.mark(session, s))["closed_externally"] is True

  async def test_allows_a_migrated_first_year_whose_only_native_voucher_is_balance_sheet_only_and_the_next_year_has_ib(self, session: AsyncSession) -> None:
    # The EHAL shape (2026-09-07): the owner re-keyed the opening voucher by hand (1930 D / 2081 K); nothing on
    # 3xxx-8xxx, and the next year's IB is already imported.
    s = await company(session, "2024-01-01", "2024-12-31")
    await journal_entry(session, s, entry_date="2024-01-01", lines=BALANCE_SHEET_ONLY)
    await period(session, s, "2025-01-01", "2025-12-31", previous_period_id=s.fiscal_period_id, opening_balance_entry_id=uuid4())
    assert (await self.mark(session, s))["closed_externally"] is True

  async def test_refuses_a_native_balance_sheet_only_year_when_the_next_year_has_no_ib(self, session: AsyncSession) -> None:
    # The normal year-end carries the balances.
    s = await company(session, "2024-01-01", "2024-12-31")
    await journal_entry(session, s, entry_date="2024-01-01", lines=BALANCE_SHEET_ONLY)
    await period(session, s, "2025-01-01", "2025-12-31", previous_period_id=s.fiscal_period_id)
    assert "saknar ingående balanser" in str(await refused(lambda: self.mark(session, s)))

  async def test_refuses_a_native_balance_sheet_only_year_when_no_next_period_exists_at_all(self, session: AsyncSession) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    await journal_entry(session, s, entry_date="2024-01-01", lines=BALANCE_SHEET_ONLY)
    assert "vanliga årsbokslutet" in str(await refused(lambda: self.mark(session, s)))

  async def test_refuses_a_period_bookkept_natively_in_accounted(self, session: AsyncSession) -> None:
    # Result accounts, no imported verifikat.
    s = await company(session, "2024-01-01", "2024-12-31")
    await journal_entry(session, s, entry_date="2024-03-01", lines=WITH_RESULT_ACCOUNTS)
    await journal_entry(session, s, entry_date="2024-04-01", lines=BALANCE_SHEET_ONLY)
    assert "vanliga årsbokslutet" in str(await refused(lambda: self.mark(session, s)))

  async def test_fails_closed_when_the_result_account_line_check_errors(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    await journal_entry(session, s, entry_date="2024-01-01", lines=BALANCE_SHEET_ONLY)
    refuse(monkeypatch, session, "FROM journal_entry_lines", "boom")
    assert "Kunde inte kontrollera periodens verifikat" in str(await refused(lambda: self.mark(session, s)))

  async def test_rejects_an_already_closed_period(self, session: AsyncSession) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    await set_period(session, s.fiscal_period_id, is_closed=True)
    assert "already closed" in str(await refused(lambda: self.mark(session, s)))

  async def test_rejects_a_period_with_its_own_closing_entry(self, session: AsyncSession) -> None:
    # The normal close applies.
    s = await company(session, "2024-01-01", "2024-12-31")
    await set_period(session, s.fiscal_period_id, closing_entry_id=uuid4())
    assert "closing entry" in str(await refused(lambda: self.mark(session, s)))

  async def test_rejects_a_period_that_has_not_ended_yet(self, session: AsyncSession) -> None:
    s = await company(session, "2999-01-01", "2999-12-31")
    assert "has not ended" in str(await refused(lambda: self.mark(session, s)))

  async def test_blocks_when_the_period_still_holds_unbooked_bank_transactions(self, session: AsyncSession) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    await journal_entry(session, s, entry_date="2024-06-01", source_type="import")
    await tx(session, s, day="2024-05-01")
    await tx(session, s, day="2024-06-01")
    assert "Kan inte klarmarkera period" in str(await refused(lambda: self.mark(session, s)))


# ── reopenExternallyClosedPeriod ───────────────────────────────────────────────────────────────────────────────


class TestReopenExternallyClosedPeriod:
  async def reopen(self, session: AsyncSession, s: Seeded) -> Any:
    return await reopen_externally_closed_period(session, s.company_id, s.user_id, s.fiscal_period_id)

  async def test_reopens_a_klarmarkerad_period_clears_the_lock_and_writes_the_audit_row(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    await set_period(session, s.fiscal_period_id, is_closed=True, closed_externally=True, locked_at=date(2026, 8, 27))
    await replica(session, "UPDATE fiscal_periods SET closed_at = TIMESTAMPTZ '2026-08-27T09:20:13Z' WHERE id = :id", {"id": s.fiscal_period_id})
    emitted = record_events(monkeypatch)
    result = await self.reopen(session, s)
    assert result["is_closed"] is False
    assert result["closed_externally"] is False
    assert result["locked_at"] is None
    assert len(emitted.of("period.unlocked")) == 1
    audit = await session.execute(
      text("SELECT count(*) FROM audit_log WHERE record_id = :r AND table_name = 'fiscal_periods' AND description LIKE 'Period reopened%'"),
      {"r": s.fiscal_period_id},
    )
    assert audit.scalar_one() == 1

  async def test_rejects_an_open_period(self, session: AsyncSession) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    assert "not closed" in str(await refused(lambda: self.reopen(session, s)))

  async def test_rejects_a_period_closed_by_a_year_end_run(self, session: AsyncSession) -> None:
    # Closing entry, not klarmarkera.
    s = await company(session, "2024-01-01", "2024-12-31")
    await set_period(session, s.fiscal_period_id, is_closed=True, closed_externally=False, closing_entry_id=uuid4())
    assert "year-end run" in str(await refused(lambda: self.reopen(session, s)))

  async def test_rejects_a_klarmarkerad_period_that_later_got_its_own_closing_entry(self, session: AsyncSession) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    await set_period(session, s.fiscal_period_id, is_closed=True, closed_externally=True, closing_entry_id=uuid4())
    assert "year-end run" in str(await refused(lambda: self.reopen(session, s)))


# ── unlockPeriod ───────────────────────────────────────────────────────────────────────────────────────────────


class TestUnlockPeriod:
  async def test_clears_locked_at_and_emits_period_unlocked(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    await set_period(session, s.fiscal_period_id, locked_at=date(2024, 12, 31))
    emitted = record_events(monkeypatch)
    result = await unlock_period(session, s.company_id, s.user_id, s.fiscal_period_id)
    assert result["locked_at"] is None
    assert len(emitted.of("period.unlocked")) == 1

  async def test_rejects_period_that_is_not_locked(self, session: AsyncSession) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    assert "not locked" in str(await refused(lambda: unlock_period(session, s.company_id, s.user_id, s.fiscal_period_id)))

  async def test_rejects_closed_period(self, session: AsyncSession) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    await set_period(session, s.fiscal_period_id, locked_at=date(2024, 12, 31), is_closed=True)
    assert "Cannot unlock a closed period" in str(await refused(lambda: unlock_period(session, s.company_id, s.user_id, s.fiscal_period_id)))


# ── findNextPeriod ─────────────────────────────────────────────────────────────────────────────────────────────


class TestFindNextPeriod:
  async def test_returns_the_period_chained_via_previous_period_id(self, session: AsyncSession) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    following = await period(session, s, "2025-01-01", "2025-12-31", previous_period_id=s.fiscal_period_id)
    assert (await find_next_period(session, s.company_id, s.fiscal_period_id) or {}).get("id") == str(following)

  async def test_falls_back_to_period_start_lookup_when_chain_is_missing(self, session: AsyncSession) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    following = await period(session, s, "2025-01-01", "2025-12-31")
    assert (await find_next_period(session, s.company_id, s.fiscal_period_id) or {}).get("id") == str(following)

  async def test_returns_null_when_no_next_period_exists(self, session: AsyncSession) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    assert await find_next_period(session, s.company_id, s.fiscal_period_id) is None

  async def test_returns_null_when_current_period_not_found(self, session: AsyncSession) -> None:
    s = await company(session, "2024-01-01", "2024-12-31")
    assert await find_next_period(session, s.company_id, uuid4()) is None

  async def test_ignores_a_chained_period_that_is_not_date_adjacent_and_falls_back_to_the_date_lookup(self, session: AsyncSession) -> None:
    # Feedback seq 249297: an SIE import had wired 2026/2027 to 2024/2025 across a missing 2025/2026.
    s = await company(session, "2024-05-01", "2025-04-30")
    await period(session, s, "2026-05-01", "2027-04-30", previous_period_id=s.fiscal_period_id)
    assert await find_next_period(session, s.company_id, s.fiscal_period_id) is None

  async def test_prefers_the_date_adjacent_period_over_a_mis_chained_one(self, session: AsyncSession) -> None:
    s = await company(session, "2024-05-01", "2025-04-30")
    await period(session, s, "2026-05-01", "2027-04-30", previous_period_id=s.fiscal_period_id)
    adjacent = await period(session, s, "2025-05-01", "2026-04-30")
    assert (await find_next_period(session, s.company_id, s.fiscal_period_id) or {}).get("id") == str(adjacent)
