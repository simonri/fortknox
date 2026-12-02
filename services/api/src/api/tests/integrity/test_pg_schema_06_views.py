# ruff: noqa: E501 (the SQL statements are kept on single lines)
"""The three views revision 0012_platform_schema_06_views creates (DECISIONS 2026-11-30).

journal_entry_followups, unbooked_bank_rows and open_bank_rows have no manifest rows; each exists at its head
definition (docs/port/schema/accounted_public_schema.sql) with its comment, and answers as the head view does: a bank
row no live verifikat books is unbooked, open only while it is neither ignored nor private, and a posted or reversed
entry carries what happened to it after it was booked.
"""

import re
from datetime import UTC, datetime
from functools import cache
from uuid import UUID

import pytest
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_posted_journal_entry, insert_transaction, scalar, seed_company
from api.tests.integrity.test_pg_schema_03_functions import HEAD_SCHEMA, PAID_OUT, reverse, run
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

VIEWS = ["journal_entry_followups", "unbooked_bank_rows", "open_bank_rows"]
STORNO_OUT = (Line("1930", debit_amount=100), Line("5410", credit_amount=100))


@cache
def head_view(name: str) -> tuple[str, str]:
  """(body, comment) of a view in the head schema; the body is compared as Postgres deparses it from a temporary copy."""
  head = HEAD_SCHEMA.read_text()
  body = re.search(rf"^CREATE VIEW public\.{name} WITH \(security_invoker='true'\) AS\n(.*?;)\n", head, re.M | re.S).group(1)
  comment = re.search(rf"^COMMENT ON VIEW public\.{name} IS '(.*)';$", head, re.M).group(1).replace("''", "'")
  return body, comment


async def ids(session: AsyncSession, view: str, company_id: UUID) -> set[UUID]:
  return {r[0] for r in await session.execute(text(f"SELECT id FROM {view} WHERE company_id = :c"), {"c": company_id})}


async def followup(session: AsyncSession, entry: UUID) -> dict:
  result = await session.execute(text("SELECT * FROM journal_entry_followups WHERE journal_entry_id = :e"), {"e": entry})
  return dict(result.mappings().one())


class TestTheViewsExist:
  @pytest.mark.parametrize("name", VIEWS)
  async def test_at_its_head_definition_with_its_comment(self, session: AsyncSession, name: str) -> None:
    await run(session, "SELECT set_config('search_path', '', true)")
    body, comment = head_view(name)
    await run(session, f"CREATE TEMP VIEW head_{name} AS {body}")
    head = await scalar(session, "SELECT pg_get_viewdef(to_regclass(:v))", v=f"pg_temp.head_{name}")
    assert await scalar(session, "SELECT pg_get_viewdef(to_regclass(:v))", v=f"public.{name}") == head
    assert await scalar(session, "SELECT obj_description(to_regclass(:v), 'pg_class')", v=f"public.{name}") == comment
    assert await scalar(session, "SELECT reloptions FROM pg_class WHERE oid = to_regclass(:v)", v=f"public.{name}") == ["security_invoker=true"]


class TestUnbookedAndOpenBankRows:
  async def test_a_row_no_live_verifikat_books_is_unbooked_and_open(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    tx = await insert_transaction(session, s.company_id, s.user_id)
    assert await ids(session, "unbooked_bank_rows", s.company_id) == {tx}
    assert await ids(session, "open_bank_rows", s.company_id) == {tx}

  async def test_a_row_its_posted_verifikat_books_is_neither(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    tx = await insert_transaction(session, s.company_id, s.user_id)
    booked = await insert_posted_journal_entry(session, s, voucher_number=1, lines=PAID_OUT)
    await run(session, "UPDATE transactions SET journal_entry_id = :e WHERE id = :t", e=booked, t=tx)
    assert await ids(session, "unbooked_bank_rows", s.company_id) == set()
    assert await ids(session, "open_bank_rows", s.company_id) == set()

  async def test_a_row_pointing_at_a_reversed_verifikat_is_unbooked(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    on_reversed = await insert_transaction(session, s.company_id, s.user_id)
    booked = await insert_posted_journal_entry(session, s, voucher_number=1, lines=PAID_OUT)
    await run(session, "UPDATE transactions SET journal_entry_id = :e WHERE id = :t", e=booked, t=on_reversed)
    await reverse(session, s, booked, 2, STORNO_OUT)
    assert await ids(session, "unbooked_bank_rows", s.company_id) == {on_reversed}
    assert await ids(session, "open_bank_rows", s.company_id) == {on_reversed}

  async def test_an_ignored_or_private_row_is_unbooked_but_not_open(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    ignored = await insert_transaction(session, s.company_id, s.user_id)
    private = await insert_transaction(session, s.company_id, s.user_id)
    unsorted = await insert_transaction(session, s.company_id, s.user_id)
    business = await insert_transaction(session, s.company_id, s.user_id)
    await run(session, "UPDATE transactions SET is_ignored = true WHERE id = :t", t=ignored)
    await run(session, "UPDATE transactions SET is_business = false WHERE id = :t", t=private)
    await run(session, "UPDATE transactions SET is_business = NULL WHERE id = :t", t=unsorted)
    await run(session, "UPDATE transactions SET is_business = true WHERE id = :t", t=business)
    assert await ids(session, "unbooked_bank_rows", s.company_id) == {ignored, private, unsorted, business}
    assert await ids(session, "open_bank_rows", s.company_id) == {unsorted, business}

  async def test_another_companys_rows_stay_out_of_the_filter(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    other = await seed_company(session)
    mine = await insert_transaction(session, s.company_id, s.user_id)
    await insert_transaction(session, other.company_id, other.user_id)
    assert await ids(session, "open_bank_rows", s.company_id) == {mine}


async def declare_vat(session: AsyncSession, s: Seeded, tax_deadline_type: str, tax_period: str, status: str = "submitted") -> None:
  await run(
    session,
    "INSERT INTO deadlines (company_id, user_id, title, due_date, tax_deadline_type, tax_period, is_completed, completed_at, status) VALUES (:c, :u, 'Moms', '2026-08-12', :type, :period, true, :at, :status)",
    c=s.company_id,
    u=s.user_id,
    type=tax_deadline_type,
    period=tax_period,
    at=datetime(2026, 8, 1, 10, tzinfo=UTC),
    status=status,
  )


class TestJournalEntryFollowups:
  async def test_a_posted_entry_with_nothing_after_it(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry = await insert_posted_journal_entry(session, s, voucher_number=1)
    row = await followup(session, entry)
    assert row["company_id"] == s.company_id
    assert (row["voucher_series"], row["voucher_number"], row["status"], row["source_type"]) == ("A", 1, "posted", "manual")
    assert (row["suggestion_count"], row["suggestion_log_id"], row["inline_correction_count"]) == (0, None, 0)
    assert (row["storno_journal_entry_id"], row["replacement_journal_entry_id"], row["days_to_reversal"]) == (None, None, None)
    assert (row["vat_period_declared"], row["vat_declared_at"], row["vat_declaration_source"]) == (False, None, None)
    assert (row["fiscal_period_id"], row["fiscal_period_closed"], row["fiscal_period_closed_at"]) == (s.fiscal_period_id, False, None)
    assert (row["company_lock_date"], row["covered_by_lock_date"]) == (None, False)

  async def test_a_draft_is_not_followed(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    draft = await insert_draft_journal_entry(session, s)
    assert await scalar(session, "SELECT count(*) FROM journal_entry_followups WHERE journal_entry_id = :e", e=draft) == 0

  async def test_a_reversed_entry_names_its_storno(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    booked = await insert_posted_journal_entry(session, s, voucher_number=1, lines=PAID_OUT)
    await reverse(session, s, booked, 2, STORNO_OUT)
    storno = await scalar(session, "SELECT reversed_by_id FROM journal_entries WHERE id = :e", e=booked)
    row = await followup(session, booked)
    assert (row["status"], row["storno_journal_entry_id"], row["days_to_reversal"]) == ("reversed", storno, 0)

  @pytest.mark.parametrize(
    ("tax_deadline_type", "tax_period", "status", "source"),
    [
      ("moms_monthly", "2026-06", "submitted", "manual"),
      ("moms_quarterly", "2026-Q2", "confirmed", "skatteverket"),
      ("moms_yearly", "2026", "submitted", "manual"),
    ],
  )
  async def test_the_declared_vat_period_containing_it(self, session: AsyncSession, tax_deadline_type: str, tax_period: str, status: str, source: str) -> None:
    s = await seed_company(session)
    entry = await insert_posted_journal_entry(session, s, voucher_number=1)
    await declare_vat(session, s, tax_deadline_type, tax_period, status)
    row = await followup(session, entry)
    assert (row["vat_period_declared"], row["vat_declared_at"], row["vat_declaration_source"]) == (True, datetime(2026, 8, 1, 10, tzinfo=UTC), source)

  async def test_another_periods_declaration_does_not_count(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry = await insert_posted_journal_entry(session, s, voucher_number=1)
    await declare_vat(session, s, "moms_monthly", "2026-05")
    assert (await followup(session, entry))["vat_period_declared"] is False

  async def test_the_company_lock_date_covering_it(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry = await insert_posted_journal_entry(session, s, voucher_number=1)
    await run(
      session,
      "INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, '2026-06-30') ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through",
      c=s.company_id,
      u=s.user_id,
    )
    row = await followup(session, entry)
    assert row["covered_by_lock_date"] is True
    assert str(row["company_lock_date"]) == "2026-06-30"
