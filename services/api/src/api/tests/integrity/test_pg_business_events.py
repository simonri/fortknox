"""Port of tests/pg/business-events.pg.test.ts: business_events and business_event_entries (migration 20261016220000),
the posting port's store, against the real schema.

- members record and read their company's events; outsiders and viewers cannot write (the kept
  enforce_company_writer_role trigger, 42501), and an outsider reads nothing (RLS for a session is the CompanyScoped
  hook, company_scope, PLAN 4.2);
- both tables are append-only: UPDATE always refused, DELETE only through a cascade or the gnubok.allow_delete
  override;
- a link joins an event and a DRAFT verifikat of the same company;
- the shape checks: kind and category keys, party type + id only, evidence capped at 2000 bytes, idempotency key
  unique per company.

Dropped under PLAN 4.1 step 4: 'grants anon nothing and nobody UPDATE' (table grants to the anon, authenticated and
service_role roles; Fortknox has no client database roles). The verifikat are committed through journal_rpc's port of
commit_journal_entry, the RPC the TS called.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.companies.scoping import company_scope
from api.models.platform import BusinessEvent
from api.tests.fixtures.pg import (
  commit_checks,
  insert_balanced_lines,
  insert_company_member,
  insert_draft_journal_entry,
  insert_user,
  refused,
  scalar,
  seed_company,
)
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

EVENT_SQL = text("""
  INSERT INTO business_events
    (id, company_id, kind, category, occurred_on, party_type, party_id, evidence, idempotency_key, subject_type, subject_id)
  VALUES (:id, :company_id, :kind, :category, CAST(CAST(:occurred_on AS text) AS date), :party_type, :party_id, CAST(:evidence AS jsonb),
          :idempotency_key, 'transaction', :subject_id)
""")

_UNSET: Any = object()


def event_params(
  company_id: UUID,
  *,
  event_id: UUID | None = None,
  kind: str = "bank.categorized",
  category: str | None = _UNSET,
  occurred_on: str = "2026-03-14",
  party_type: str | None = None,
  party_id: UUID | None = None,
  evidence: Any = None,
  idempotency_key: str | None = None,
) -> dict[str, Any]:
  return {
    "id": event_id or uuid4(),
    "company_id": company_id,
    "kind": kind,
    "category": "expense.software" if category is _UNSET else category,
    "occurred_on": occurred_on,
    "party_type": party_type,
    "party_id": party_id,
    "evidence": json.dumps(evidence if evidence is not None else {}),
    "idempotency_key": idempotency_key,
    "subject_id": uuid4(),
  }


async def insert_event(session: AsyncSession, company_id: UUID, **row: Any) -> UUID:
  params = event_params(company_id, **row)
  await session.execute(EVENT_SQL, params)
  return params["id"]


async def link(session: AsyncSession, event_id: UUID, entry_id: UUID, company_id: UUID, role: str = "produced") -> None:
  await session.execute(
    text("INSERT INTO business_event_entries (business_event_id, journal_entry_id, company_id, role) VALUES (:e, :je, :c, :r)"),
    {"e": event_id, "je": entry_id, "c": company_id, "r": role},
  )


async def commit(session: AsyncSession, company_id: UUID, entry_id: UUID) -> None:
  await commit_journal_entry(session, company_id, str(entry_id))
  await commit_checks(session)


async def seen(session: AsyncSession, event_id: UUID) -> int:
  return len((await session.execute(select(BusinessEvent.id).where(BusinessEvent.id == event_id))).all())


@asynccontextmanager
async def allow_delete(session: AsyncSession) -> AsyncIterator[None]:
  """The operator and sandbox-teardown override, transaction-local as the TS's set_config(..., true)."""
  await session.execute(text("SELECT set_config('gnubok.allow_delete', 'true', true)"))
  try:
    yield
  finally:
    await session.execute(text("SELECT set_config('gnubok.allow_delete', '', true)"))


class TestBusinessEvents:
  async def test_lets_a_member_record_and_read_events_of_their_company_and_nobody_else(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    other = await seed_company(session)

    async with company_scope(session, owner.user_id, owner.company_id):
      params = event_params(owner.company_id)
      await session.execute(EVENT_SQL, params)
      assert await seen(session, params["id"]) == 1

    # An outsider can neither write into the company nor read it.
    async with company_scope(session, other.user_id, other.company_id):
      async with refused(session) as outsider_write:
        await session.execute(EVENT_SQL, event_params(owner.company_id))
    assert outsider_write.sqlstate == "42501"
    event_id = await insert_event(session, owner.company_id)
    async with company_scope(session, other.user_id, other.company_id):
      assert await seen(session, event_id) == 0

    # A viewer reads but does not write.
    viewer = await insert_user(session)
    await insert_company_member(session, owner.company_id, viewer, "viewer")
    async with company_scope(session, viewer, owner.company_id):
      assert await seen(session, event_id) == 1
      async with refused(session) as viewer_write:
        await session.execute(EVENT_SQL, event_params(owner.company_id))
    assert viewer_write.sqlstate == "42501"

  async def test_is_append_only_update_refused_delete_only_under_the_override_or_through_a_cascade(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    event_id = await insert_event(session, s.company_id)
    entry_id = await insert_draft_journal_entry(session, s)
    await link(session, event_id, entry_id, s.company_id)

    for statement in (
      "UPDATE business_events SET category = 'expense.other' WHERE id = :e",
      "UPDATE business_event_entries SET role = 'reversal' WHERE business_event_id = :e",
      "DELETE FROM business_event_entries WHERE business_event_id = :e",
      "DELETE FROM business_events WHERE id = :e",
    ):
      async with refused(session, "append-only"):
        await session.execute(text(statement), {"e": event_id})

    # Under the operator and sandbox-teardown override (the only way a verifikat, even a draft, is ever deleted), the
    # verifikat takes its link with it and the event goes only when deleted itself.
    async with allow_delete(session):
      await session.execute(text("DELETE FROM journal_entry_lines WHERE journal_entry_id = :je"), {"je": entry_id})
      await session.execute(text("DELETE FROM journal_entries WHERE id = :je"), {"je": entry_id})
      assert await scalar(session, "SELECT count(*) FROM business_event_entries WHERE business_event_id = :e", e=event_id) == 0
      assert await scalar(session, "SELECT count(*) FROM business_events WHERE id = :e", e=event_id) == 1
      await session.execute(text("DELETE FROM business_events WHERE id = :e"), {"e": event_id})
    assert await scalar(session, "SELECT count(*) FROM business_events WHERE id = :e", e=event_id) == 0

  async def test_goes_with_its_company_in_the_real_sandbox_teardown_cleanup_sandbox_user(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await session.execute(text("INSERT INTO company_settings (user_id, company_id, is_sandbox) VALUES (:u, :c, true)"), {"u": s.user_id, "c": s.company_id})
    event_id = await insert_event(session, s.company_id)
    entry_id = await insert_draft_journal_entry(session, s)
    await link(session, event_id, entry_id, s.company_id)
    await insert_balanced_lines(session, entry_id, 400)
    await commit(session, s.company_id, entry_id)

    await session.execute(text("SELECT cleanup_sandbox_user(:u)"), {"u": s.user_id})

    left = (
      await session.execute(
        text("""
          SELECT (SELECT count(*) FROM business_events WHERE id = :e)::int AS events,
                 (SELECT count(*) FROM business_event_entries WHERE business_event_id = :e)::int AS links
        """),
        {"e": event_id},
      )
    ).one()
    assert dict(left._mapping) == {"events": 0, "links": 0}

  async def test_links_an_event_only_to_a_draft_verifikat_of_its_own_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    other = await seed_company(session)
    event_id = await insert_event(session, s.company_id)

    # A posted verifikat: refused, an event is never attached afterwards.
    posted = await insert_draft_journal_entry(session, s)
    await insert_balanced_lines(session, posted, 100)
    await commit(session, s.company_id, posted)
    async with refused(session, "BUSINESS_EVENT_LINK_NOT_DRAFT"):
      await link(session, event_id, posted, s.company_id)

    # Another company's draft, or another company's event: refused.
    foreign_draft = await insert_draft_journal_entry(session, other)
    async with refused(session, "BUSINESS_EVENT_LINK_COMPANY_MISMATCH"):
      await link(session, event_id, foreign_draft, s.company_id)
    foreign_event = await insert_event(session, other.company_id)
    draft = await insert_draft_journal_entry(session, s)
    async with refused(session, "BUSINESS_EVENT_LINK_COMPANY_MISMATCH"):
      await link(session, foreign_event, draft, s.company_id)

    # The draft of its own company: linked, once per pair, roles from the list.
    await link(session, event_id, draft, s.company_id)
    async with refused(session) as twice:
      await link(session, event_id, draft, s.company_id)
    assert twice.sqlstate == "23505"
    second = await insert_draft_journal_entry(session, s)
    async with refused(session) as bad_role:
      await link(session, event_id, second, s.company_id, "paid")
    assert bad_role.sqlstate == "23514"
    await link(session, event_id, second, s.company_id, "reversal")

    # The link survives the draft being posted: the voucher number is drawn after the link, and posting changes
    # nothing in the link tables.
    await insert_balanced_lines(session, draft, 250)
    await commit(session, s.company_id, draft)
    row = (
      await session.execute(
        text("""
          SELECT je.status, je.voucher_number FROM business_event_entries l
            JOIN journal_entries je ON je.id = l.journal_entry_id
           WHERE l.business_event_id = :e AND l.journal_entry_id = :je
        """),
        {"e": event_id, "je": draft},
      )
    ).one()
    assert row.status == "posted"
    assert row.voucher_number > 0

  async def test_checks_the_shapes_keys_party_type_and_id_only_evidence_cap_idempotency_per_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    other = await seed_company(session)

    async def refused_with(sqlstate: str, company_id: UUID, **row: Any) -> None:
      async with refused(session) as refusal:
        await insert_event(session, company_id, **row)
      assert refusal.sqlstate == sqlstate, row

    await refused_with("23514", s.company_id, kind="Bank Categorized")
    await refused_with("23514", s.company_id, kind="bank")
    await refused_with("23514", s.company_id, category="Expense Software")
    await insert_event(session, s.company_id, category=None)
    await insert_event(session, s.company_id, category="se.tax.settlement")

    await refused_with("23514", s.company_id, party_type="person", party_id=uuid4())
    await refused_with("23514", s.company_id, party_type="supplier")
    await insert_event(session, s.company_id, party_type="supplier", party_id=uuid4())

    await refused_with("23514", s.company_id, evidence={"note": "x" * 2100})
    await refused_with("23514", s.company_id, evidence=["not", "an", "object"])

    await insert_event(session, s.company_id, idempotency_key="import:job-1")
    await refused_with("23505", s.company_id, idempotency_key="import:job-1")
    await insert_event(session, other.company_id, idempotency_key="import:job-1")
    # NULL keys never collide.
    await insert_event(session, s.company_id)
    await insert_event(session, s.company_id)

    # A retried write of the same port-made id is the same row.
    same = uuid4()
    await insert_event(session, s.company_id, event_id=same)
    await refused_with("23505", s.company_id, event_id=same)
