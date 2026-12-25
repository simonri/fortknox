"""Port of tests/pg/skattekonto-link-audit.pg.test.ts (20261101003500_skattekonto_link_audit, accounted#50, PH 171): who
linked a skattekonto row to a verifikat, unlinked it, ignored or restored it, and when, lands in audit_log through
write_audit_log(); the sync's own updates of the mirror (status, amounts, texts, proposals) and inserts write nothing; a
deleted draft that unlinks its rows is logged under the person who deleted it; the actor is resolved like every
write_audit_log row.

A service-role request acting for someone is a DBContext naming the person and the credential, as in
test_pg_audit_actor_from_request.py. The last case reads the report's sources, a stub of reports.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.db import DBContext, sanctioned, set_session_context
from api.common.db.context import ActorType
from api.reports.behandlingshistorik import behandlingshistorik_sources
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_company_member,
  insert_draft_journal_entry,
  insert_posted_journal_entry,
  insert_user,
  scalar,
  seed_company,
  step,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LINK = "UPDATE skattekonto_transactions SET journal_entry_id = :e WHERE id = :id"
UNLINK = "UPDATE skattekonto_transactions SET journal_entry_id = NULL WHERE id = :id"
IGNORE = "UPDATE skattekonto_transactions SET is_ignored = true, suggested_journal_entry_id = NULL, suggested_at = NULL WHERE id = :id"
RESTORE = "UPDATE skattekonto_transactions SET is_ignored = false WHERE id = :id"


@dataclass(frozen=True, slots=True)
class Books:
  """A company with its owner, an admin who did not create anything, a posted verifikat on 1630 and an open skattekonto row."""

  seeded: Seeded
  admin_id: UUID
  entry_id: UUID
  row_id: UUID


async def insert_skattekonto_row(session: AsyncSession, company_id: UUID) -> UUID:
  """A settled Skatteverket event as the sync writes it: unlinked, not ignored."""
  row_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO skattekonto_transactions (id, company_id, dedup_key, transaktionsdatum, transaktionstext, belopp_skatteverket, status)
      VALUES (:id, :c, :key, '2026-06-15', 'Debiterad preliminärskatt', -1000, 'booked')
    """),
    {"id": row_id, "c": company_id, "key": f"pg-real-{row_id}"},
  )
  return row_id


async def books_with_row(session: AsyncSession) -> Books:
  seeded = await seed_company(session)
  admin_id = await insert_user(session)
  await insert_company_member(session, seeded.company_id, admin_id, "admin")
  entry_id = await insert_posted_journal_entry(
    session,
    seeded,
    voucher_number=1,
    lines=(Line("2510", debit_amount=1000), Line("1630", credit_amount=1000)),
    entry_date=date(2026, 6, 15),
    description="Preliminärskatt juni",
  )
  return Books(seeded, admin_id, entry_id, await insert_skattekonto_row(session, seeded.company_id))


async def write(session: AsyncSession, sql: str, **params: Any) -> None:
  await step(session, text(sql), params)


async def audit_rows(session: AsyncSession, row_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT action, company_id, user_id, actor_id, actor_type, actor_label, old_state, new_state FROM audit_log
       WHERE table_name = 'skattekonto_transactions' AND record_id = :r
       ORDER BY created_at, xmin::text::bigint
    """),
    {"r": row_id},
  )
  return [dict(row) for row in rows.mappings()]


def transitions(rows: list[dict[str, Any]]) -> list[tuple[tuple[str | None, str | None], tuple[bool, bool]]]:
  """The link transition each audit row records: old and new journal_entry_id, old and new is_ignored."""
  return [
    (
      (row["old_state"]["journal_entry_id"], row["new_state"]["journal_entry_id"]),
      (row["old_state"]["is_ignored"], row["new_state"]["is_ignored"]),
    )
    for row in rows
  ]


def actor_of(row: dict[str, Any]) -> tuple[UUID | None, UUID | None, str | None, str | None]:
  return row["user_id"], row["actor_id"], row["actor_type"], row["actor_label"]


@asynccontextmanager
async def acting_for(session: AsyncSession, actor_type: ActorType, label: str, user_id: UUID | None = None) -> AsyncIterator[None]:
  await set_session_context(session, DBContext(user_id=user_id, actor_type=actor_type, actor_label=label))
  try:
    yield
  finally:
    await set_session_context(session, DBContext())


class TestAuditSkattekontoTransactionsLink:
  async def test_a_signed_in_admin_linking_a_row_is_logged_under_the_admin_with_the_link_before_and_after(self, session: AsyncSession) -> None:
    b = await books_with_row(session)
    async with as_user(session, b.admin_id, b.seeded.company_id):
      await write(
        session,
        """
        UPDATE skattekonto_transactions SET journal_entry_id = :e, suggested_journal_entry_id = NULL, suggested_at = NULL
         WHERE id = :id AND journal_entry_id IS NULL
        """,
        id=b.row_id,
        e=b.entry_id,
      )

    [row] = await audit_rows(session, b.row_id)
    assert (row["action"], row["company_id"]) == ("UPDATE", b.seeded.company_id)
    assert actor_of(row) == (b.admin_id, b.admin_id, "user", None)
    assert transitions([row]) == [((None, str(b.entry_id)), (False, False))]
    # write_audit_log keeps the whole row: the report names the event from it.
    kept = {key: row["new_state"][key] for key in ("transaktionsdatum", "transaktionstext", "status")}
    assert kept == {"transaktionsdatum": "2026-06-15", "transaktionstext": "Debiterad preliminärskatt", "status": "booked"}
    assert Decimal(str(row["new_state"]["belopp_skatteverket"])) == -1000

  async def test_link_unlink_ignore_and_restore_are_each_one_row(self, session: AsyncSession) -> None:
    b = await books_with_row(session)
    async with as_user(session, b.admin_id, b.seeded.company_id):
      await write(session, LINK, id=b.row_id, e=b.entry_id)
      for change in (UNLINK, IGNORE, RESTORE):
        await write(session, change, id=b.row_id)

    rows = await audit_rows(session, b.row_id)
    assert [row["action"] for row in rows] == ["UPDATE"] * 4
    assert {(row["user_id"], row["actor_type"]) for row in rows} == {(b.admin_id, "user")}
    entry = str(b.entry_id)
    assert transitions(rows) == [
      ((None, entry), (False, False)),
      ((entry, None), (False, False)),
      ((None, None), (False, True)),
      ((None, None), (True, False)),
    ]

  async def test_the_sync_writes_nothing_inserts_conflict_updates_of_the_mirror_and_proposals_and_a_no_op_link(self, session: AsyncSession) -> None:
    b = await books_with_row(session)
    async with acting_for(session, "cron", "skattekonto-sync"):
      # The sync's upsert: every fetched row, conflict-updated in place.
      await write(
        session,
        """
        INSERT INTO skattekonto_transactions (company_id, dedup_key, transaktionsdatum, transaktionstext, belopp_skatteverket, status)
        SELECT company_id, dedup_key, transaktionsdatum, 'Debiterad preliminärskatt juni', belopp_skatteverket, 'booked'
          FROM skattekonto_transactions WHERE id = :id
        ON CONFLICT (company_id, dedup_key) DO UPDATE
          SET transaktionstext = EXCLUDED.transaktionstext, status = EXCLUDED.status, ranteberakningsdatum = '2026-06-20'
        """,
        id=b.row_id,
      )
      # The proposal refresh.
      await write(
        session, "UPDATE skattekonto_transactions SET suggested_journal_entry_id = :e, suggested_at = now() WHERE id = :id", id=b.row_id, e=b.entry_id
      )
      await write(session, "UPDATE skattekonto_transactions SET suggested_journal_entry_id = NULL, suggested_at = NULL WHERE id = :id", id=b.row_id)
    assert await scalar(session, "SELECT transaktionstext FROM skattekonto_transactions WHERE id = :id", id=b.row_id) == "Debiterad preliminärskatt juni"
    # A new row arriving.
    fresh = await insert_skattekonto_row(session, b.seeded.company_id)
    assert await audit_rows(session, b.row_id) == []
    assert await audit_rows(session, fresh) == []

    # Writing the link it already has, or the ignored flag it already has, is no change either.
    await write(session, LINK, id=b.row_id, e=b.entry_id)
    assert len(await audit_rows(session, b.row_id)) == 1
    await write(session, "UPDATE skattekonto_transactions SET journal_entry_id = :e, status = 'booked' WHERE id = :id", id=b.row_id, e=b.entry_id)
    await write(session, RESTORE, id=fresh)
    assert len(await audit_rows(session, b.row_id)) == 1
    assert await audit_rows(session, fresh) == []

  async def test_an_mcp_connector_linking_for_an_admin_names_the_admin_and_the_connector(self, session: AsyncSession) -> None:
    b = await books_with_row(session)
    async with acting_for(session, "mcp_oauth", "Claude (Anthropic)", b.admin_id):
      await write(session, LINK, id=b.row_id, e=b.entry_id)

    rows = await audit_rows(session, b.row_id)
    assert [actor_of(row) for row in rows] == [(b.admin_id, b.admin_id, "mcp_oauth", "Claude (Anthropic)")]
    assert transitions(rows) == [((None, str(b.entry_id)), (False, False))]

  async def test_a_server_write_that_names_no_person_keeps_the_credential_and_no_user(self, session: AsyncSession) -> None:
    """The row has no user_id to fall back on."""
    b = await books_with_row(session)
    async with acting_for(session, "api_key", "Integration"):
      await write(session, IGNORE, id=b.row_id)
    await write(session, RESTORE, id=b.row_id)

    assert [actor_of(row) for row in await audit_rows(session, b.row_id)] == [(None, None, "api_key", "Integration"), (None, None, "user", None)]

  async def test_deleting_a_linked_draft_unlinks_the_row_and_logs_it_under_the_person_who_deleted_it(self, session: AsyncSession) -> None:
    b = await books_with_row(session)
    draft = await insert_draft_journal_entry(session, b.seeded, entry_date=date(2026, 6, 15))
    await write(session, LINK, id=b.row_id, e=draft)

    # The BFL escape hatch every deletion door sets.
    async with as_user(session, b.admin_id, b.seeded.company_id), sanctioned(session, "gnubok.allow_delete"):
      await write(session, "DELETE FROM journal_entries WHERE id = :id", id=draft)

    assert await scalar(session, "SELECT count(*) FROM journal_entries WHERE id = :id", id=draft) == 0
    assert await scalar(session, "SELECT journal_entry_id FROM skattekonto_transactions WHERE id = :id", id=b.row_id) is None
    rows = await audit_rows(session, b.row_id)
    # The setup link (no session: no user), then the unlink by the admin.
    assert transitions(rows) == [((None, str(draft)), (False, False)), ((str(draft), None), (False, False))]
    assert (rows[1]["user_id"], rows[1]["actor_type"]) == (b.admin_id, "user")

  async def test_stays_out_of_the_sandbox_teardown(self, session: AsyncSession) -> None:
    b = await books_with_row(session)
    async with sanctioned(session, "gnubok.sandbox_cleanup"):
      await write(session, LINK, id=b.row_id, e=b.entry_id)
    assert await scalar(session, "SELECT journal_entry_id FROM skattekonto_transactions WHERE id = :id", id=b.row_id) == b.entry_id
    assert await audit_rows(session, b.row_id) == []

  @pytest.mark.needs_stub("api.reports.behandlingshistorik.behandlingshistorik_sources")
  async def test_behandlingshistorik_sources_hands_the_rows_to_the_report(self, session: AsyncSession) -> None:
    b = await books_with_row(session)
    await write(session, LINK, id=b.row_id, e=b.entry_id)
    await write(session, UNLINK, id=b.row_id)

    now = datetime.now(UTC)
    async with as_user(session, b.seeded.user_id, b.seeded.company_id):
      sources = await behandlingshistorik_sources(
        session, b.seeded.company_id, b.seeded.fiscal_period_id, now - timedelta(hours=1), now + timedelta(hours=1), False
      )
    logged = [row["action"] for row in sources["audit"] if row["table_name"] == "skattekonto_transactions" and str(row["record_id"]) == str(b.row_id)]
    assert logged == ["UPDATE", "UPDATE"]
