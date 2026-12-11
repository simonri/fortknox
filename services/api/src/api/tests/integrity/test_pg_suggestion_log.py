"""Port of tests/pg/suggestion-log.pg.test.ts: suggestion_log (20261011140008), one row per bookkeeping decision.
Members read their own company's rows and record their own decisions, viewers and strangers cannot write, nobody can
change a row (the kept suggestion_log_append_only), and a row leaves only with the bank line, inbox item, document or
company it describes. An approved staged operation is a decision too (kind 'operation', 20261016150000), named by its
pending_operation_id.

The reads are the CompanyScoped hook (api.companies.scoping.company_scope, PLAN 4.2), so they go through the ORM. The
viewer's and stranger's INSERT meet the kept enforce_company_writer_role trigger (42501, "row-level security"), which
in Accounted stood behind the INSERT policy. The member's UPDATE and DELETE, refused for want of grants in Accounted,
run as the member and meet the append-only trigger. Dropped under PLAN 4.1 step 4: the first third of "refuses a
decision recorded in another user's name, or by a viewer or a stranger", the owner recording a decision with
resolved_by naming the viewer: that was the policy's WITH CHECK resolved_by = auth.uid(), which has no database
counterpart (the writer names resolved_by from the request's user).
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.companies.scoping import company_scope
from api.models.platform import SuggestionLog
from api.tests.fixtures.pg import as_user, insert_company_member, insert_transaction, insert_user, refused, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SUGGESTIONS = json.dumps(
  [
    {"source": "assistant", "rank": 0, "proposal": {"account": "5410", "vat_treatment": "standard_25"}, "confidence": 0.8},
    {"source": "rule", "rank": 1, "proposal": {"account": "6110", "vat_treatment": "standard_25"}},
  ]
)
FINAL = json.dumps({"account": "5410", "vat_treatment": "standard_25"})


@dataclass(frozen=True, slots=True)
class World:
  user_id: UUID
  company_id: UUID
  viewer_id: UUID
  stranger_id: UUID
  transaction_id: UUID
  decision_id: UUID


async def insert_decision(session: AsyncSession, company_id: UUID, transaction_id: UUID, resolved_by: UUID) -> UUID:
  return await scalar(
    session,
    """
      INSERT INTO suggestion_log (company_id, kind, transaction_id, suggestions, acted_on, final, outcome, actor_type, resolved_by)
      VALUES (:c, 'bank_line', :t, CAST(:s AS jsonb), 0, CAST(:f AS jsonb), 'accepted', 'user', :r)
      RETURNING id
    """,
    c=company_id,
    t=transaction_id,
    s=SUGGESTIONS,
    f=FINAL,
    r=resolved_by,
  )


async def row_exists(session: AsyncSession, log_id: UUID) -> bool:
  return await scalar(session, "SELECT count(*) FROM suggestion_log WHERE id = :id", id=log_id) == 1


async def visible(session: AsyncSession, log_id: UUID) -> int:
  return len((await session.execute(select(SuggestionLog.id).where(SuggestionLog.id == log_id))).all())


@asynccontextmanager
async def allow_delete(session: AsyncSession) -> AsyncIterator[None]:
  """The operator and sandbox-teardown override, transaction-local as the TS's set_config(..., true)."""
  await session.execute(text("SELECT set_config('gnubok.allow_delete', 'true', true)"))
  try:
    yield
  finally:
    await session.execute(text("SELECT set_config('gnubok.allow_delete', '', true)"))


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> World:
  s = await seed_company(session)
  viewer_id = await insert_user(session)
  await insert_company_member(session, s.company_id, viewer_id, "viewer")
  stranger_id = await insert_user(session)
  transaction_id = await insert_transaction(session, s.company_id, s.user_id)
  decision_id = await insert_decision(session, s.company_id, transaction_id, s.user_id)
  return World(s.user_id, s.company_id, viewer_id, stranger_id, transaction_id, decision_id)


class TestSuggestionLog:
  async def test_lets_a_member_record_their_own_decision_and_read_it_back(self, session: AsyncSession, world: World) -> None:
    w = world
    async with company_scope(session, w.user_id, w.company_id):
      log_id = await insert_decision(session, w.company_id, w.transaction_id, w.user_id)
      recorded = (await session.execute(select(SuggestionLog.outcome, SuggestionLog.acted_on).where(SuggestionLog.id == log_id))).all()
    assert [r._asdict() for r in recorded] == [{"outcome": "accepted", "acted_on": 0}]

  async def test_shows_a_viewer_the_company_rows_and_a_stranger_nothing(self, session: AsyncSession, world: World) -> None:
    w = world
    async with company_scope(session, w.viewer_id, w.company_id):
      assert await visible(session, w.decision_id) == 1
    async with company_scope(session, w.stranger_id, w.company_id):
      assert await visible(session, w.decision_id) == 0

  async def test_refuses_a_decision_recorded_by_a_viewer_or_a_stranger(self, session: AsyncSession, world: World) -> None:
    w = world
    for who in (w.viewer_id, w.stranger_id):
      async with as_user(session, who):
        async with refused(session, "row-level security") as refusal:
          await insert_decision(session, w.company_id, w.transaction_id, who)
      assert refusal.sqlstate == "42501"

  async def test_gives_members_no_update_or_delete(self, session: AsyncSession, world: World) -> None:
    w = world
    async with as_user(session, w.user_id):
      async with refused(session, "append-only"):
        await session.execute(text("UPDATE suggestion_log SET outcome = 'changed' WHERE id = :id"), {"id": w.decision_id})
      async with refused(session, "append-only"):
        await session.execute(text("DELETE FROM suggestion_log WHERE id = :id"), {"id": w.decision_id})
    assert await row_exists(session, w.decision_id)

  async def test_refuses_update_and_a_direct_delete_even_for_the_table_owner(self, session: AsyncSession, world: World) -> None:
    w = world
    async with refused(session, "append-only"):
      await session.execute(text("UPDATE suggestion_log SET outcome = 'changed' WHERE id = :id"), {"id": w.decision_id})
    async with refused(session, "append-only"):
      await session.execute(text("DELETE FROM suggestion_log WHERE id = :id"), {"id": w.decision_id})
    assert await row_exists(session, w.decision_id)

  async def test_still_refuses_update_under_allow_delete_but_lets_a_delete_through(self, session: AsyncSession, world: World) -> None:
    w = world
    log_id = await insert_decision(session, w.company_id, w.transaction_id, w.user_id)
    async with allow_delete(session):
      async with refused(session, "append-only"):
        await session.execute(text("UPDATE suggestion_log SET outcome = 'changed' WHERE id = :id"), {"id": log_id})
      await session.execute(text("DELETE FROM suggestion_log WHERE id = :id"), {"id": log_id})
    assert not await row_exists(session, log_id)

  async def test_goes_with_the_bank_line_it_describes(self, session: AsyncSession, world: World) -> None:
    w = world
    dismissed = await insert_transaction(session, w.company_id, w.user_id, description="Avfärdad rad")
    log_id = await insert_decision(session, w.company_id, dismissed, w.user_id)
    await session.execute(text("DELETE FROM transactions WHERE id = :id"), {"id": dismissed})
    assert not await row_exists(session, log_id)

  async def test_checks_the_row_shape(self, session: AsyncSession, world: World) -> None:
    w = world

    async def insert(columns: str, values: str, **params: object) -> int:
      result = await session.execute(
        text(f"INSERT INTO suggestion_log (company_id, kind, actor_type, {columns}) VALUES (:c, 'bank_line', 'user', {values})"),
        {"c": w.company_id, **params},
      )
      return result.rowcount  # type: ignore[attr-defined]

    # A bank-line decision names its bank line.
    async with refused(session, "suggestion_log_subject"):
      await insert("outcome, final", "'manual', CAST(:f AS jsonb)", f=FINAL)
    # acted_on is set exactly for accepted and changed, and points into the list.
    async with refused(session, "suggestion_log_acted_on"):
      await insert("transaction_id, outcome, final", ":t, 'accepted', CAST(:f AS jsonb)", t=w.transaction_id, f=FINAL)
    async with refused(session, "suggestion_log_acted_on"):
      await insert(
        "transaction_id, suggestions, acted_on, outcome, final",
        ":t, CAST(:s AS jsonb), 2, 'changed', CAST(:f AS jsonb)",
        t=w.transaction_id,
        s=SUGGESTIONS,
        f=FINAL,
      )
    async with refused(session, "suggestion_log_acted_on"):
      await insert("transaction_id, suggestions, outcome, final", ":t, '{}'::jsonb, 'manual', CAST(:f AS jsonb)", t=w.transaction_id, f=FINAL)
    # Only a dismissal has nothing booked.
    async with refused(session, "suggestion_log_final"):
      await insert("transaction_id, outcome", ":t, 'manual'", t=w.transaction_id)
    async with refused(session, "suggestion_log_final"):
      await insert("transaction_id, outcome, final", ":t, 'dismissed', CAST(:f AS jsonb)", t=w.transaction_id, f=FINAL)
    assert await insert("transaction_id, outcome", ":t, 'dismissed'", t=w.transaction_id) == 1

  async def test_records_an_approved_staged_operation_as_a_decision_whose_subject_is_the_operation(self, session: AsyncSession, world: World) -> None:
    w = world
    operation_id = uuid4()
    suggestions = json.dumps(
      [
        {
          "source": "pending_operation",
          "source_id": str(operation_id),
          "rank": 0,
          "proposal": {"operation_type": "create_voucher", "risk_level": "medium"},
          "matches_final": True,
        }
      ]
    )
    final = json.dumps({"journal_entry_id": str(uuid4()), "operation_type": "create_voucher"})

    async def insert_operation(pending_operation_id: UUID | None) -> UUID:
      return await scalar(
        session,
        """
          INSERT INTO suggestion_log
            (company_id, kind, pending_operation_id, suggestions, acted_on, final, outcome, actor_type, resolved_by,
             policy_version, confidence_band, input_hash)
          VALUES (:c, 'operation', :op, CAST(:s AS jsonb), 0, CAST(:f AS jsonb), 'accepted', 'user', :u,
                  'staged-approval.1;approver=person', 'review', :h)
          RETURNING id
        """,
        c=w.company_id,
        op=pending_operation_id,
        s=suggestions,
        f=final,
        u=w.user_id,
        h="b" * 64,
      )

    # A member records the approval they made, and reads it back: no bank line, inbox item or document, the operation
    # is the subject.
    async with company_scope(session, w.user_id, w.company_id):
      log_id = await insert_operation(operation_id)
      recorded = (
        await session.execute(
          select(
            SuggestionLog.kind,
            SuggestionLog.pending_operation_id,
            SuggestionLog.transaction_id,
            SuggestionLog.inbox_item_id,
            SuggestionLog.document_id,
            SuggestionLog.confidence_band,
          ).where(SuggestionLog.id == log_id)
        )
      ).all()
    assert [r._asdict() for r in recorded] == [
      {
        "kind": "operation",
        "pending_operation_id": operation_id,
        "transaction_id": None,
        "inbox_item_id": None,
        "document_id": None,
        "confidence_band": "review",
      }
    ]

    # Without the operation it names nothing.
    async with refused(session, "suggestion_log_subject"):
      await insert_operation(None)
    # A kind outside the vocabulary is refused.
    async with refused(session, "suggestion_log_kind_check"):
      await session.execute(
        text("INSERT INTO suggestion_log (company_id, kind, pending_operation_id, outcome, actor_type) VALUES (:c, 'voucher', :op, 'dismissed', 'user')"),
        {"c": w.company_id, "op": operation_id},
      )
    # The bank-line and underlag subjects are unchanged: an operation id does not stand in for them.
    for kind in ("bank_line", "inbox_item"):
      async with refused(session, "suggestion_log_subject"):
        await session.execute(
          text("INSERT INTO suggestion_log (company_id, kind, pending_operation_id, outcome, actor_type) VALUES (:c, :k, :op, 'dismissed', 'user')"),
          {"c": w.company_id, "k": kind, "op": operation_id},
        )

  async def test_refuses_an_actor_outside_the_commit_vocabulary(self, session: AsyncSession, world: World) -> None:
    w = world
    async with refused(session, "actor_type"):
      await session.execute(
        text("""
          INSERT INTO suggestion_log (id, company_id, kind, transaction_id, outcome, actor_type)
          VALUES (:id, :c, 'bank_line', :t, 'dismissed', 'robot')
        """),
        {"id": uuid4(), "c": w.company_id, "t": w.transaction_id},
      )
