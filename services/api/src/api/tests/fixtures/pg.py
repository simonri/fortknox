"""Row inserters for tests against the migrated database: the port of Accounted's tests/pg/fixtures.ts.

Accounted seeded through the superuser pool and committed. Here every row goes through the test's own session
and lives in its outer transaction, which the `session` fixture rolls back. Two consequences:

- A statement expected to fail runs inside `refused()`, a savepoint, so the transaction survives it.
- Deferred constraint triggers (check_balance_on_post, check_balance_on_posted_insert) fire at COMMIT, which a
  test never reaches. `commit_checks()` runs them where the commit would.

Accounted's `withUserContext` (a JWT for auth.uid()) is `as_user()`: the app.* session context the triggers read.
"""

import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.dates import today_iso_stockholm
from api.common.db import DBContext, set_session_context
from sqlalchemy import Executable, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class Seeded:
  user_id: UUID
  company_id: UUID
  fiscal_period_id: UUID


@dataclass(frozen=True, slots=True)
class Line:
  account_number: str
  debit_amount: Decimal | int | str = 0
  credit_amount: Decimal | int | str = 0
  currency: str = "SEK"
  line_description: str | None = None
  dimensions: dict[str, str] = field(default_factory=dict)


DEFAULT_LINES = (Line("1930", debit_amount=1000), Line("3001", credit_amount=1000))


async def scalar(session: AsyncSession, sql: str, **params: Any) -> Any:
  return (await session.execute(text(sql), params)).scalar_one_or_none()


async def step(session: AsyncSession, statement: Executable, params: dict[str, Any] | None = None) -> None:
  """One write in a subtransaction of its own. Accounted's tests made each write in a transaction of its own and
  ordered audit_log by created_at; here the test is one transaction, so created_at (now()) ties. A subtransaction
  gets the next xid, so `ORDER BY created_at, xmin::text::bigint` reads the audit rows in the order of the writes."""
  async with session.begin_nested():
    await session.execute(statement, params)


async def insert_user(session: AsyncSession, user_id: UUID | None = None) -> UUID:
  user_id = user_id or uuid4()
  await session.execute(
    text("INSERT INTO users (id, auth0_sub, email) VALUES (:id, :sub, :email)"),
    {"id": user_id, "sub": f"auth0|{user_id}", "email": f"pg-real-{user_id}@test.invalid"},
  )
  return user_id


async def insert_company(
  session: AsyncSession, created_by: UUID, *, name: str = "Test AB", entity_type: str = "aktiebolag", team_id: UUID | None = None
) -> UUID:
  company_id = uuid4()
  await session.execute(
    text("INSERT INTO companies (id, name, entity_type, created_by, team_id) VALUES (:id, :name, :entity_type, :created_by, :team_id)"),
    {"id": company_id, "name": name, "entity_type": entity_type, "created_by": created_by, "team_id": team_id},
  )
  return company_id


async def insert_company_member(session: AsyncSession, company_id: UUID, user_id: UUID, role: str = "owner") -> None:
  await session.execute(text("INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, :r)"), {"c": company_id, "u": user_id, "r": role})


async def insert_fiscal_period(
  session: AsyncSession,
  user_id: UUID,
  company_id: UUID,
  *,
  is_closed: bool = False,
  period_start: date = date(2026, 1, 1),
  period_end: date = date(2026, 12, 31),
  name: str = "2026",
) -> UUID:
  period_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO fiscal_periods (id, user_id, company_id, name, period_start, period_end, is_closed, closed_at)
      VALUES (:id, :u, :c, :name, :start, :end, :closed, CASE WHEN :closed THEN now() END)
    """),
    {"id": period_id, "u": user_id, "c": company_id, "name": name, "start": period_start, "end": period_end, "closed": is_closed},
  )
  return period_id


async def insert_current_fiscal_year(session: AsyncSession, user_id: UUID, company_id: UUID) -> None:
  """An open year around today, next to the 2026 one, for what is dated the day it is made; nothing while today is in 2026."""
  year = date.fromisoformat(today_iso_stockholm()).year
  if year != 2026:
    await insert_fiscal_period(session, user_id, company_id, period_start=date(year, 1, 1), period_end=date(year, 12, 31), name=str(year))


async def seed_company(session: AsyncSession, *, is_closed: bool = False) -> Seeded:
  """A user, their company with an owner membership, and an open (or closed) 2026 fiscal period."""
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  return Seeded(user_id, company_id, await insert_fiscal_period(session, user_id, company_id, is_closed=is_closed))


async def set_active_company(session: AsyncSession, user_id: UUID, company_id: UUID) -> None:
  await session.execute(
    text("""
      INSERT INTO user_preferences (user_id, active_company_id) VALUES (:u, :c)
      ON CONFLICT (user_id) DO UPDATE SET active_company_id = EXCLUDED.active_company_id
    """),
    {"u": user_id, "c": company_id},
  )


async def insert_cash_account(
  session: AsyncSession, company_id: UUID, ledger_account: str, *, currency: str = "SEK", source: str = "manual", is_primary: bool = False
) -> UUID:
  cash_account_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO cash_accounts (id, company_id, ledger_account, currency, is_primary, enabled, source)
      VALUES (:id, :c, :account, :currency, :primary, true, :source)
    """),
    {"id": cash_account_id, "c": company_id, "account": ledger_account, "currency": currency, "primary": is_primary, "source": source},
  )
  return cash_account_id


async def insert_transaction(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  *,
  amount: Decimal | int = -100,
  transaction_date: date = date(2026, 6, 1),
  description: str = "Test tx",
  journal_entry_id: UUID | None = None,
  cash_account_id: UUID | None = None,
) -> UUID:
  transaction_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO transactions (id, company_id, user_id, currency, amount, date, description, journal_entry_id, cash_account_id, is_ignored, category)
      VALUES (:id, :c, :u, 'SEK', :amount, :date, :description, :je, :cash, false, 'uncategorized')
    """),
    {
      "id": transaction_id,
      "c": company_id,
      "u": user_id,
      "amount": amount,
      "date": transaction_date,
      "description": description,
      "je": journal_entry_id,
      "cash": cash_account_id,
    },
  )
  return transaction_id


async def insert_document(session: AsyncSession, seeded: Seeded, journal_entry_id: UUID | None) -> UUID:
  document_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments
        (id, user_id, company_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash, journal_entry_id)
      VALUES (:id, :u, :c, :path, 'A31_underlag.pdf', 1024, 'application/pdf', :sha, :je)
    """),
    {
      "id": document_id,
      "u": seeded.user_id,
      "c": seeded.company_id,
      "path": f"documents/{seeded.user_id}/{document_id}.pdf",
      "sha": uuid4().hex.ljust(64, "0"),
      "je": journal_entry_id,
    },
  )
  return document_id


async def _import_batch(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status)
    VALUES (:c, :u, 'pg-import-fixture.se', md5(gen_random_uuid()::text), 4, 'completed') RETURNING id
    """,
    c=company_id,
    u=user_id,
  )


async def _insert_header(
  session: AsyncSession,
  seeded: Seeded,
  *,
  user_id: UUID | None,
  entry_date: date,
  description: str,
  voucher_series: str,
  voucher_number: int,
  source_type: str,
  source_id: UUID | None,
  reverses_id: UUID | None = None,
  correction_of_id: UUID | None = None,
  committed_by: UUID | None = None,
  fiscal_period_id: UUID | None = None,
  legacy_import: bool = False,
  bank_booking_context: Sequence[dict[str, Any]] = (),
  committed_at: datetime | None = None,
) -> UUID:
  entry_id = uuid4()
  # The import fixture batch (SIE provenance guard): an import-sourced entry names the import it came from. A legacy
  # import (Accounted's legacyImport: explicit pre-backbone data) has none, so the provenance guard is off for it.
  batch = await _import_batch(session, seeded.company_id, seeded.user_id) if source_type == "import" and not legacy_import else None
  if legacy_import:
    await session.execute(text("ALTER TABLE journal_entries DISABLE TRIGGER guard_sie_entry_provenance"))
  await session.execute(
    text("""
      INSERT INTO journal_entries
        (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description,
         source_type, source_id, status, reverses_id, correction_of_id, committed_by, import_batch_id, source_ordinal, source_content_hash,
         bank_booking_context, committed_at)
      VALUES (:id, :u, :c, :fp, :number, :series, :entry_date, :description, :source_type, :source_id, 'draft',
              :reverses_id, :correction_of_id, :committed_by, :batch,
              CASE WHEN CAST(:batch AS uuid) IS NOT NULL THEN 0 END,
              CASE WHEN CAST(:batch AS uuid) IS NOT NULL THEN repeat('a', 64) END,
              CAST(:bank_booking_context AS jsonb), CAST(:committed_at AS timestamptz))
    """),
    {
      "id": entry_id,
      "u": user_id or seeded.user_id,
      "c": seeded.company_id,
      "fp": fiscal_period_id or seeded.fiscal_period_id,
      "number": voucher_number,
      "series": voucher_series,
      "entry_date": entry_date,
      "description": description,
      "source_type": source_type,
      "source_id": source_id,
      "reverses_id": reverses_id,
      "correction_of_id": correction_of_id,
      "committed_by": committed_by,
      "batch": batch,
      "bank_booking_context": json.dumps(list(bank_booking_context), default=str),
      "committed_at": committed_at,
    },
  )
  if legacy_import:
    await session.execute(text("ALTER TABLE journal_entries ENABLE TRIGGER guard_sie_entry_provenance"))
  return entry_id


async def insert_lines(session: AsyncSession, entry_id: UUID, lines: Sequence[Line]) -> None:
  for sort_order, line in enumerate(lines):
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines
          (journal_entry_id, account_number, debit_amount, credit_amount, currency, line_description, sort_order, dimensions)
        VALUES (:je, :account, :debit, :credit, :currency, :description, :sort_order, CAST(:dimensions AS jsonb))
      """),
      {
        "je": entry_id,
        "account": line.account_number,
        "debit": Decimal(line.debit_amount),
        "credit": Decimal(line.credit_amount),
        "currency": line.currency,
        "description": line.line_description,
        "sort_order": sort_order,
        "dimensions": json.dumps(line.dimensions),
      },
    )


async def insert_balanced_lines(session: AsyncSession, entry_id: UUID, amount: int = 1000) -> None:
  await insert_lines(session, entry_id, (Line("1930", debit_amount=amount), Line("3001", credit_amount=amount)))


async def insert_draft_journal_entry(
  session: AsyncSession,
  seeded: Seeded,
  *,
  user_id: UUID | None = None,
  entry_date: date = date(2026, 6, 1),
  description: str = "Test entry",
  voucher_series: str = "A",
  voucher_number: int = 0,
  source_type: str = "manual",
  source_id: UUID | None = None,
  committed_by: UUID | None = None,
  fiscal_period_id: UUID | None = None,
  legacy_import: bool = False,
  committed_at: datetime | None = None,
) -> UUID:
  """A draft header without lines. voucher_number 0 is the placeholder the engine overwrites on commit."""
  return await _insert_header(
    session,
    seeded,
    user_id=user_id,
    entry_date=entry_date,
    description=description,
    voucher_series=voucher_series,
    voucher_number=voucher_number,
    source_type=source_type,
    source_id=source_id,
    committed_by=committed_by,
    fiscal_period_id=fiscal_period_id,
    legacy_import=legacy_import,
    committed_at=committed_at,
  )


async def post(session: AsyncSession, entry_id: UUID) -> None:
  await session.execute(text("UPDATE journal_entries SET status = 'posted' WHERE id = :id"), {"id": entry_id})
  await commit_checks(session)


async def insert_posted_journal_entry(
  session: AsyncSession,
  seeded: Seeded,
  *,
  voucher_number: int,
  lines: Sequence[Line] = DEFAULT_LINES,
  user_id: UUID | None = None,
  entry_date: date = date(2026, 6, 1),
  description: str = "Test entry",
  voucher_series: str = "A",
  source_type: str = "manual",
  source_id: UUID | None = None,
  reverses_id: UUID | None = None,
  correction_of_id: UUID | None = None,
  fiscal_period_id: UUID | None = None,
  legacy_import: bool = False,
  bank_booking_context: Sequence[dict[str, Any]] = (),
  committed_at: datetime | None = None,
) -> UUID:
  """A draft, its lines, then draft -> posted, with every accounting guard on (as Accounted's fixture). A
  committed_at preset is kept by set_committed_at only when no user context is set (a trusted writer)."""
  entry_id = await _insert_header(
    session,
    seeded,
    user_id=user_id,
    entry_date=entry_date,
    description=description,
    voucher_series=voucher_series,
    voucher_number=voucher_number,
    source_type=source_type,
    source_id=source_id,
    reverses_id=reverses_id,
    correction_of_id=correction_of_id,
    fiscal_period_id=fiscal_period_id,
    legacy_import=legacy_import,
    bank_booking_context=bank_booking_context,
    committed_at=committed_at,
  )
  await insert_lines(session, entry_id, lines)
  await post(session, entry_id)
  return entry_id


async def insert_posted_bank_journal_entry(
  session: AsyncSession,
  seeded: Seeded,
  *,
  transaction_id: UUID,
  voucher_number: int,
  lines: Sequence[Line] = DEFAULT_LINES,
  entry_date: date = date(2026, 6, 1),
  description: str = "Test entry",
  voucher_series: str = "A",
  committed_at: datetime | None = None,
) -> UUID:
  """Accounted's insertPostedBankJournalEntry: a bank_transaction verifikat whose bank_booking_context is a real
  snapshot of its (same-company) source transaction, as application posting writes it."""
  rows = (
    (
      await session.execute(
        text("""
        SELECT t.id AS transaction_id, t.cash_account_id, t.date::text AS date, t.amount::float8 AS amount,
               COALESCE(t.currency, 'SEK') AS currency,
               public.bank_anchor_settlement_account(t.company_id, t.cash_account_id, t.currency) AS settlement_account
          FROM transactions t WHERE t.id = :t AND t.company_id = :c
      """),
        {"t": transaction_id, "c": seeded.company_id},
      )
    )
    .mappings()
    .all()
  )
  if len(rows) != 1:
    raise AssertionError("Expected one same-company bank fixture source")
  return await insert_posted_journal_entry(
    session,
    seeded,
    voucher_number=voucher_number,
    lines=lines,
    entry_date=entry_date,
    description=description,
    voucher_series=voucher_series,
    source_type="bank_transaction",
    source_id=transaction_id,
    bank_booking_context=[dict(rows[0])],
    committed_at=committed_at,
  )


async def commit_checks(session: AsyncSession) -> None:
  """Fire the deferred constraint triggers now, as COMMIT would, and defer them again for what follows.

  The two balance checks are the database's only deferrable constraints, so ALL names exactly them."""
  await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
  await session.execute(text("SET CONSTRAINTS ALL DEFERRED"))


async def entry_status(session: AsyncSession, entry_id: UUID) -> tuple[str, int]:
  row = (
    await session.execute(
      text("SELECT status, (SELECT count(*) FROM journal_entry_lines l WHERE l.journal_entry_id = je.id) FROM journal_entries je WHERE id = :id"),
      {"id": entry_id},
    )
  ).one()
  return row[0], row[1]


@asynccontextmanager
async def as_user(session: AsyncSession, user_id: UUID, company_id: UUID | None = None) -> AsyncIterator[None]:
  """Accounted's withUserContext: the statements in the block run as the user (app.user_id), then as no one."""
  await set_session_context(session, DBContext(user_id=user_id, company_id=company_id, actor_type="user"))
  try:
    yield
  finally:
    await set_session_context(session, DBContext())


@dataclass(slots=True)
class Refusal:
  message: str = ""
  sqlstate: str | None = None
  constraint: str | None = None


@asynccontextmanager
async def refused(session: AsyncSession, match: str | None = None) -> AsyncIterator[Refusal]:
  """The block's statement must fail in the database. It runs in a savepoint, so the test carries on after it."""
  refusal = Refusal()
  with pytest.raises(DBAPIError, match=match) as raised:
    async with session.begin_nested():
      yield refusal
  cause = raised.value.orig.__cause__ if raised.value.orig is not None else None
  refusal.message = str(cause) if cause is not None else str(raised.value)
  refusal.sqlstate = getattr(cause, "sqlstate", None)
  refusal.constraint = getattr(cause, "constraint_name", None)


async def constraint_definition(session: AsyncSession, table: str, name: str) -> tuple[str, bool]:
  """A constraint's definition and whether it is validated; ('', False) when the table has none of that name."""
  row = (
    await session.execute(
      text("SELECT pg_get_constraintdef(oid), convalidated FROM pg_constraint WHERE conrelid = CAST(CAST(:t AS text) AS regclass) AND conname = :n"),
      {"t": f"public.{table}", "n": name},
    )
  ).one_or_none()
  return (row[0], row[1]) if row else ("", False)


@asynccontextmanager
async def swedish_today(session: AsyncSession, day: date) -> AsyncIterator[None]:
  """Accounted's withSwedishToday: public.stockholm_today() answers `day` in the block."""
  definition = await scalar(session, "SELECT pg_get_functiondef('public.stockholm_today()'::regprocedure)")
  await session.execute(text(f"CREATE OR REPLACE FUNCTION public.stockholm_today() RETURNS date LANGUAGE sql STABLE AS $$ SELECT date '{day}' $$"))
  try:
    yield
  finally:
    # exec_driver_sql: the definition may hold a colon.
    await (await session.connection()).exec_driver_sql(definition)
