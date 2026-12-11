"""Port of tests/pg/one-click-review-controls.pg.test.ts: one click under the company's and the rule's control
(migration 20261030131517, accounted#130 step 1).

- company_settings.direct_booking_enabled defaults on, an owner can turn it off, a member cannot, and the change is
  audited. The settings policy (company_settings_update = user_is_company_admin) is the predicate the settings doors
  carry on the UPDATE itself, as in tests/integrity/test_pg_company_settings_admin_gate.py, so the writes run it as
  the user.
- categorization_templates.always_review defaults off, anyone who may write can set it, a viewer cannot, and the change
  is a rule change in the audit trail (audit_categorization_templates_update), unlike the learning columns.
  categorization_templates has no writer-role trigger: the viewer is refused by the rule door's gate
  (with_route_context require_write, auth's require_write_permission), so that case asserts the gate and that nothing
  reached the trail.
- suggestion_log.review_shown is written in the INSERT and, like every column of the table, never changed afterwards
  (the kept suggestion_log_append_only). The company's read is the CompanyScoped hook (ORM, company_scope).

The TS's beforeAll company is a per-test fixture.
"""

from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.auth.service import require_write_permission
from api.companies.scoping import company_scope
from api.models.platform import SuggestionLog
from api.tests.fixtures.pg import as_user, insert_company_member, insert_transaction, insert_user, refused, seed_company, set_active_company, step
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@dataclass(frozen=True, slots=True)
class Company:
  owner_id: UUID
  company_id: UUID
  transaction_id: UUID


@pytest_asyncio.fixture
async def company(session: AsyncSession) -> Company:
  s = await seed_company(session)
  await set_active_company(session, s.user_id, s.company_id)
  await session.execute(text("INSERT INTO company_settings (user_id, company_id) VALUES (:u, :c) ON CONFLICT DO NOTHING"), {"u": s.user_id, "c": s.company_id})
  return Company(s.user_id, s.company_id, await insert_transaction(session, s.company_id, s.user_id))


async def member(session: AsyncSession, c: Company, role: str) -> UUID:
  user_id = await insert_user(session)
  await insert_company_member(session, c.company_id, user_id, role)
  await set_active_company(session, user_id, c.company_id)
  return user_id


async def template(session: AsyncSession, c: Company) -> UUID:
  template_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO categorization_templates (id, company_id, counterparty_name, debit_account, credit_account, source, occurrence_count)
      VALUES (:id, :c, :name, '6540', '1930', 'sie_import', 140)
    """),
    {"id": template_id, "c": c.company_id, "name": f"leverantor {str(template_id)[:8]}"},
  )
  return template_id


async def audited_always_review(session: AsyncSession, template_id: UUID) -> list[tuple[str | None, str | None]]:
  rows = await session.execute(
    text("""
      SELECT old_state->>'always_review', new_state->>'always_review' FROM audit_log
      WHERE table_name = 'categorization_templates' AND record_id = :id AND action = 'UPDATE'
      ORDER BY created_at, xmin::text::bigint
    """),
    {"id": template_id},
  )
  return [(r[0], r[1]) for r in rows]


SWITCH_OFF = """
  UPDATE company_settings SET direct_booking_enabled = false
  WHERE company_id = :c AND public.user_is_company_admin(company_id)
  RETURNING direct_booking_enabled
"""


class TestDirectBookingEnabled:
  async def test_is_on_for_a_company_that_never_touched_it(self, session: AsyncSession, company: Company) -> None:
    on = (await session.execute(text("SELECT direct_booking_enabled FROM company_settings WHERE company_id = :c"), {"c": company.company_id})).scalar_one()
    assert on is True

  async def test_cannot_be_switched_by_a_member_the_settings_row_is_owner_and_admin_only(self, session: AsyncSession, company: Company) -> None:
    member_id = await member(session, company, "member")
    async with as_user(session, member_id, company.company_id):
      written = await session.execute(text(SWITCH_OFF), {"c": company.company_id})
      assert written.all() == []

  async def test_is_switched_off_by_the_owner_and_the_change_is_in_the_audit_trail(self, session: AsyncSession, company: Company) -> None:
    async with as_user(session, company.owner_id, company.company_id):
      written = (await session.execute(text(SWITCH_OFF), {"c": company.company_id})).scalars().all()
    audited = (
      await session.execute(
        text("""
          SELECT old_state->>'direct_booking_enabled', new_state->>'direct_booking_enabled' FROM audit_log
          WHERE table_name = 'company_settings' AND company_id = :c AND action = 'UPDATE'
          ORDER BY created_at DESC, xmin::text::bigint DESC LIMIT 1
        """),
        {"c": company.company_id},
      )
    ).all()
    assert written == [False]
    assert [tuple(r) for r in audited] == [("true", "false")]


class TestAlwaysReview:
  async def test_defaults_off_and_an_imported_rule_keeps_its_source_until_a_booking_here_lifts_it(self, session: AsyncSession, company: Company) -> None:
    template_id = await template(session, company)
    row = (await session.execute(text("SELECT always_review, source FROM categorization_templates WHERE id = :id"), {"id": template_id})).one()
    assert tuple(row) == (False, "sie_import")

  async def test_is_set_by_anyone_who_may_write_and_logged_as_a_rule_change(self, session: AsyncSession, company: Company) -> None:
    template_id = await template(session, company)
    member_id = await member(session, company, "member")
    async with company_scope(session, member_id, company.company_id):
      assert (await require_write_permission(session, member_id)).ok is True
      written = (
        (
          await session.execute(
            text("UPDATE categorization_templates SET always_review = true WHERE id = :id AND company_id = :c RETURNING always_review"),
            {"id": template_id, "c": company.company_id},
          )
        )
        .scalars()
        .all()
      )
      audited = await audited_always_review(session, template_id)
      # A learning-only write after it adds nothing to the trail.
      await step(
        session,
        text("UPDATE categorization_templates SET occurrence_count = occurrence_count + 1, last_seen_date = CURRENT_DATE WHERE id = :id"),
        {"id": template_id},
      )
      after_learning = await audited_always_review(session, template_id)
    assert written == [True]
    assert audited == [("false", "true")]
    assert len(after_learning) == 1

  async def test_cannot_be_set_by_a_viewer(self, session: AsyncSession, company: Company) -> None:
    template_id = await template(session, company)
    viewer_id = await member(session, company, "viewer")
    async with company_scope(session, viewer_id, company.company_id):
      assert (await require_write_permission(session, viewer_id)).ok is False
    assert await audited_always_review(session, template_id) == []


SUGGESTIONS = '[{"source":"counterparty_template","source_id":"cp:x","rank":0,"proposal":{},"confidence":0.95}]'
FINAL = '{"journal_entry_id":null,"account":"6540","vat_treatment":null,"lines":[]}'


async def decision(session: AsyncSession, c: Company, review_shown: bool | None) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO suggestion_log
          (company_id, kind, transaction_id, suggestions, acted_on, final, outcome, actor_type, resolved_by, review_shown)
        VALUES (:c, 'bank_line', :tx, CAST(:suggestions AS jsonb), 0, CAST(:final AS jsonb), 'accepted', 'user', :u, :shown)
        RETURNING id
      """),
      {"c": c.company_id, "tx": c.transaction_id, "suggestions": SUGGESTIONS, "final": FINAL, "u": c.owner_id, "shown": review_shown},
    )
  ).scalar_one()


class TestReviewShown:
  async def test_is_readable_by_the_company_as_the_receipts_read_it(self, session: AsyncSession, company: Company) -> None:
    log_id = await decision(session, company, False)
    async with company_scope(session, company.owner_id, company.company_id):
      read = (await session.execute(select(SuggestionLog.review_shown).where(SuggestionLog.id == log_id))).scalars().all()
    assert read == [False]

  async def test_keeps_a_one_click_a_review_and_an_unsaid_decision_apart(self, session: AsyncSession, company: Company) -> None:
    ids = [await decision(session, company, False), await decision(session, company, True), await decision(session, company, None)]
    rows = (await session.execute(select(SuggestionLog.id, SuggestionLog.review_shown).where(SuggestionLog.id.in_(ids)))).all()
    by_id = {r[0]: r[1] for r in rows}
    assert [by_id[i] for i in ids] == [False, True, None]

  async def test_is_never_changed_afterwards_the_decision_log_stays_append_only(self, session: AsyncSession, company: Company) -> None:
    log_id = await decision(session, company, False)
    async with refused(session, "append-only"):
      await session.execute(text("UPDATE suggestion_log SET review_shown = true WHERE id = :id"), {"id": log_id})
