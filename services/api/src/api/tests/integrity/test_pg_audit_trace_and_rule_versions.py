"""Port of tests/pg/audit-trace-and-rule-versions.pg.test.ts (migration 20261128110000_audit_trace_and_rule_versions),
against the kept SQL:

- public.request_trace_id() reads the x-accounted-trace header from `request.headers`, and audit_log.trace_id takes it
  as its default, so every audited row a request writes names the request;
- categorization_templates.version goes up when what the rule books changes, and only then
  (categorization_templates_bump_version).

Accounted presented each request the way PostgREST does: a role, its JWT claims and the headers in `request.headers`.
Fortknox has no PostgREST and no roles (PLAN 4.1 step 4), and nothing sets `request.headers` yet (FOLLOWUPS,
platform.schema.01: trace-header.ts is auth.api.05's), so the header is set the way PostgREST set it, for the block of
the request only: the test is one transaction, so the setting is cleared after the block where Accounted's request
transaction ended. A service-role request is the trusted server path (no user), a signed-in one `as_user`.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import as_user, insert_draft_journal_entry, refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# The header src/lib/supabase/trace-header.ts names (TRACE_HEADER); the kept request_trace_id() reads this key.
TRACE_HEADER = "x-accounted-trace"
TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"


async def _set_headers(session: AsyncSession, headers: str) -> None:
  await session.execute(text("SELECT set_config('request.headers', :h, true)"), {"h": headers})


@asynccontextmanager
async def request_with_headers(session: AsyncSession, headers: dict[str, str]) -> AsyncIterator[None]:
  """A request carrying these headers: the block's statements see them, the ones after it do not."""
  await _set_headers(session, json.dumps(headers))
  try:
    yield
  finally:
    await _set_headers(session, "")


async def trace_id_for(session: AsyncSession, headers: str | None) -> str | None:
  async with session.begin_nested() as tx:
    if headers is not None:
      await _set_headers(session, headers)
    trace = await scalar(session, "SELECT public.request_trace_id()")
    await tx.rollback()
  return trace


async def audit_traces(session: AsyncSession, table: str, record_id: UUID, action: str) -> list[str | None]:
  rows = await session.execute(
    text("SELECT trace_id FROM audit_log WHERE table_name = :t AND record_id = :r AND action = :a ORDER BY created_at, id"),
    {"t": table, "r": record_id, "a": action},
  )
  return list(rows.scalars())


async def insert_rule(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  rule_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO categorization_templates (id, user_id, company_id, counterparty_name, debit_account, credit_account)
      VALUES (:id, :u, :c, 'telia', '6212', '1930')
    """),
    {"id": rule_id, "u": user_id, "c": company_id},
  )
  return rule_id


async def version_of(session: AsyncSession, rule_id: UUID) -> int:
  return await scalar(session, "SELECT version FROM categorization_templates WHERE id = :id", id=rule_id)


async def update_rule(session: AsyncSession, set_clause: str, rule_id: UUID) -> None:
  await session.execute(text(f"UPDATE categorization_templates SET {set_clause} WHERE id = :id"), {"id": rule_id})


class TestRequestTraceId:
  async def test_reads_the_requests_trace_from_the_header_postgrest_hands_the_transaction(self, session: AsyncSession) -> None:
    assert await trace_id_for(session, json.dumps({TRACE_HEADER: TRACE, "user-agent": "supabase-js-node"})) == TRACE

  async def test_is_null_outside_a_request_and_without_the_header(self, session: AsyncSession) -> None:
    assert await trace_id_for(session, None) is None
    assert await trace_id_for(session, json.dumps({"user-agent": "supabase-js-node"})) is None
    assert await trace_id_for(session, "") is None

  async def test_takes_only_the_trace_id_form_32_lowercase_hex(self, session: AsyncSession) -> None:
    assert await trace_id_for(session, json.dumps({TRACE_HEADER: TRACE.upper()})) is None
    assert await trace_id_for(session, json.dumps({TRACE_HEADER: TRACE[1:]})) is None
    assert await trace_id_for(session, json.dumps({TRACE_HEADER: f"{TRACE}0"})) is None
    assert await trace_id_for(session, json.dumps({TRACE_HEADER: "not-a-trace"})) is None

  async def test_never_reads_the_key_out_of_another_header_value(self, session: AsyncSession) -> None:
    forged = json.dumps({"x-other": f'"{TRACE_HEADER}":"{TRACE}"'}, separators=(",", ":"))
    assert await trace_id_for(session, forged) is None


class TestAuditLogTraceId:
  async def test_a_service_role_requests_audited_write_keeps_its_trace_a_verifikats_included(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    rule_id = await insert_rule(session, seeded.company_id, seeded.user_id)
    entry_id = await insert_draft_journal_entry(session, seeded)

    async with request_with_headers(session, {TRACE_HEADER: TRACE}):
      await update_rule(session, "debit_account = '6540'", rule_id)
      await session.execute(text("UPDATE journal_entries SET description = 'Telia mobil' WHERE id = :id"), {"id": entry_id})

    assert await audit_traces(session, "categorization_templates", rule_id, "UPDATE") == [TRACE]
    assert await audit_traces(session, "journal_entries", entry_id, "UPDATE") == [TRACE]

  async def test_a_signed_in_users_request_keeps_its_trace_too(self, session: AsyncSession) -> None:
    # It is a correlation hint, not an identity.
    seeded = await seed_company(session)
    rule_id = await insert_rule(session, seeded.company_id, seeded.user_id)

    async with as_user(session, seeded.user_id, seeded.company_id), request_with_headers(session, {TRACE_HEADER: TRACE}):
      written = await session.execute(
        text("UPDATE categorization_templates SET credit_account = '1940' WHERE id = :id AND company_id = :c RETURNING id"),
        {"id": rule_id, "c": seeded.company_id},
      )
      assert len(written.all()) == 1

    assert await audit_traces(session, "categorization_templates", rule_id, "UPDATE") == [TRACE]

  async def test_a_write_outside_a_request_or_without_the_header_records_no_trace(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    rule_id = await insert_rule(session, seeded.company_id, seeded.user_id)

    async with request_with_headers(session, {"user-agent": "supabase-js-node"}):
      await update_rule(session, "debit_account = '6540'", rule_id)

    assert await audit_traces(session, "categorization_templates", rule_id, "INSERT") == [None]
    assert await audit_traces(session, "categorization_templates", rule_id, "UPDATE") == [None]

  async def test_refuses_a_trace_that_is_not_a_trace_id_from_a_writer_that_names_the_column(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    async with refused(session, "audit_log_trace_id_format"):
      await session.execute(
        text("""
          INSERT INTO audit_log (user_id, company_id, action, table_name, record_id, trace_id)
          VALUES (:u, :c, 'UPDATE', 'companies', :c, 'NOT-A-TRACE')
        """),
        {"u": seeded.user_id, "c": seeded.company_id},
      )


class TestCategorizationTemplatesVersion:
  async def test_starts_at_1_and_goes_up_by_one_for_each_change_to_accounts_moms_pattern_or_dimensions(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    rule_id = await insert_rule(session, seeded.company_id, seeded.user_id)
    assert await version_of(session, rule_id) == 1

    await update_rule(session, "debit_account = '6540'", rule_id)
    assert await version_of(session, rule_id) == 2

    await update_rule(session, "vat_treatment = 'standard_25', vat_account = '2641'", rule_id)
    assert await version_of(session, rule_id) == 3

    await update_rule(session, """default_dimensions = '{"1": "100"}'::jsonb""", rule_id)
    assert await version_of(session, rule_id) == 4

  async def test_keeps_the_version_for_learning_the_ladder_and_the_origin(self, session: AsyncSession) -> None:
    # They change who says yes, not what is booked.
    seeded = await seed_company(session)
    rule_id = await insert_rule(session, seeded.company_id, seeded.user_id)

    await update_rule(
      session,
      """occurrence_count = occurrence_count + 1, confidence = 0.9, last_seen_date = '2026-11-01',
         counterparty_aliases = ARRAY['TELIA SVERIGE'], corrections = 1, source = 'user_approved'""",
      rule_id,
    )
    await update_rule(session, "mode = 'paused'", rule_id)
    await update_rule(session, "is_active = true, mode = 'propose'", rule_id)
    await update_rule(session, "always_review = true", rule_id)

    assert await version_of(session, rule_id) == 1

  async def test_is_owned_by_the_trigger_a_written_version_is_ignored(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    rule_id = await insert_rule(session, seeded.company_id, seeded.user_id)

    await update_rule(session, "version = 99", rule_id)
    assert await version_of(session, rule_id) == 1

    await update_rule(session, "version = 99, debit_account = '6540'", rule_id)
    assert await version_of(session, rule_id) == 2

  async def test_a_change_of_what_the_rule_books_is_audited_with_the_new_version(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    rule_id = await insert_rule(session, seeded.company_id, seeded.user_id)

    await update_rule(session, "debit_account = '6540'", rule_id)

    rows = await session.execute(
      text("""
        SELECT (old_state ->> 'version')::int AS before, (new_state ->> 'version')::int AS after
          FROM audit_log
         WHERE table_name = 'categorization_templates' AND record_id = :id AND action = 'UPDATE'
      """),
      {"id": rule_id},
    )
    assert [tuple(r) for r in rows] == [(1, 2)]
