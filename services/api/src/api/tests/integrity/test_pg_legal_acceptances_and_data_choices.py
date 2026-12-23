"""Port of tests/pg/legal-acceptances-and-data-choices.pg.test.ts (migrations 20261021170000 and 20261102124000).

legal_acceptances is append-only and a person reads and writes only their own rows, inside their own companies.
user_preferences carries the analytics consent. The company's data choices go through set_company_data_choice: owner or
admin only, nothing written for a choice equal to the current state (the default included), an audit_log row for every
change.

- run: the own record and read, the foreign-company and no-company refusals, the hidden rows, the once-per-person key,
  the three CHECKs, the signup row and the analytics consent. RLS is dropped (PLAN 4.1 step 4): the policies' company
  halves run under tenancy's company_scope (PLAN 4.2), so an ORM write outside the member's company (another company, or
  none) is refused before it reaches the database (CrossTenantWriteError) where the WITH CHECK refused it, and an ORM
  read sees only the company's rows, which hides another person's company-less row. The policies' person half
  (user_id = auth.uid()) has no database counterpart: the acceptance writers take the user id from the session. The
  service role is the trusted writer with no user context.
- run: the five set_company_data_choice cases, on tenancy's api.companies.data_choices.set_company_data_choice.
- dropped (PLAN 4.1 step 4): 'is append-only for the authenticated and service roles' and 'is not callable by the
  authenticated role' assert role grants (permission denied); Fortknox has no API roles and no trigger stands in.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

import pytest
from api.companies.data_choices import set_company_data_choice
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.models.platform import LegalAcceptance, LegalAcceptanceMethod
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, refused, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


INSERT_ACCEPTANCE = text("INSERT INTO legal_acceptances (user_id, document_key, version, method) VALUES (:u, :key, :version, :method)")


async def set_choice(session: AsyncSession, company_id: UUID, key: str, enabled: bool, decided_by: UUID) -> dict[str, Any]:
  """The service role's call: set_company_data_choice(company, key, enabled, decided_by, 'user', NULL). Accounted committed
  each call; a savepoint of its own gives its audit row the next xid (see api.tests.fixtures.pg.step)."""
  async with session.begin_nested():
    return await set_company_data_choice(session, company_id, key, enabled, decided_by, "user", None)


async def config_row(session: AsyncSession, company_id: UUID, key: str) -> dict[str, Any] | None:
  row = (
    (
      await session.execute(
        text("""
          SELECT enabled, source, decided_by, decided_at FROM company_capability_config
           WHERE company_id = :c AND capability_key = :key
        """),
        {"c": company_id, "key": key},
      )
    )
    .mappings()
    .first()
  )
  return dict(row) if row is not None else None


async def audit_rows(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  rows = (
    (
      await session.execute(
        text("""
          SELECT action, user_id, new_state, description FROM audit_log
           WHERE company_id = :c AND table_name = 'company_capability_config'
           ORDER BY created_at, xmin::text::bigint
        """),
        {"c": company_id},
      )
    )
    .mappings()
    .all()
  )
  return [dict(row) for row in rows]


class TestLegalAcceptances:
  async def test_lets_a_person_record_and_read_their_own_acceptance(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    async with company_scope(session, seeded.user_id, seeded.company_id):
      session.add(
        LegalAcceptance(
          user_id=seeded.user_id, company_id=seeded.company_id, document_key="terms", version="2026-03-05", method=LegalAcceptanceMethod.ACCEPT_ALL
        )
      )
      await session.flush()
      rows = (await session.execute(select(LegalAcceptance.document_key, LegalAcceptance.version, LegalAcceptance.method))).all()
    assert [tuple(row) for row in rows] == [("terms", "2026-03-05", "accept_all")]

  async def test_refuses_a_row_for_another_person_or_for_a_company_the_person_is_not_in(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    other = await insert_user(session)
    foreign = await seed_company(session)

    async with company_scope(session, seeded.user_id, seeded.company_id):
      with pytest.raises(CrossTenantWriteError):
        async with session.begin_nested():
          session.add(LegalAcceptance(user_id=other, document_key="terms", version="2026-03-05", method=LegalAcceptanceMethod.ACCEPT_ALL))
          await session.flush()

      with pytest.raises(CrossTenantWriteError):
        async with session.begin_nested():
          session.add(
            LegalAcceptance(
              user_id=seeded.user_id,
              company_id=foreign.company_id,
              document_key="terms",
              version="2026-03-05",
              method=LegalAcceptanceMethod.ACCEPT_ALL,
            )
          )
          await session.flush()
    count = (await session.execute(text("SELECT count(*) FROM legal_acceptances WHERE user_id IN (:a, :b)"), {"a": seeded.user_id, "b": other})).scalar_one()
    assert count == 0

  async def test_hides_other_peoples_rows(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    other = await insert_user(session)
    await session.execute(INSERT_ACCEPTANCE, {"u": other, "key": "dpa", "version": "2026-10-21", "method": "accept_documents"})
    async with company_scope(session, seeded.user_id, seeded.company_id):
      rows = (await session.execute(select(LegalAcceptance.id))).all()
    assert rows == []

  async def test_records_a_document_version_once_per_person(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    params = {"u": seeded.user_id, "key": "terms", "version": "2026-03-05", "method": "accept_all"}
    await session.execute(INSERT_ACCEPTANCE, params)
    async with refused(session, "legal_acceptances_once"):
      await session.execute(INSERT_ACCEPTANCE, params)

  async def test_rejects_a_malformed_document_key_version_or_method(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    for key, version, method, constraint in (
      ("Terms!", "2026-03-05", "accept_all", "legal_acceptances_document_key_check"),
      ("terms", "v1", "accept_all", "legal_acceptances_version_check"),
      ("terms", "2026-03-05", "clicked", "legal_acceptances_method_check"),
    ):
      async with refused(session, constraint):
        await session.execute(INSERT_ACCEPTANCE, {"u": seeded.user_id, "key": key, "version": version, "method": method})

  async def test_accepts_a_signup_row_from_the_service_role_with_no_company(self, session: AsyncSession) -> None:
    # Migration 20261102124000: the signup routes record the acceptance through the service role, before the new person
    # has a session.
    seeded = await seed_company(session)
    await session.execute(
      text("""
        INSERT INTO legal_acceptances (user_id, company_id, document_key, version, method)
        VALUES (:u, NULL, 'terms', '2026-03-05', 'signup'), (:u, NULL, 'dpa', '2026-10-21', 'signup')
      """),
      {"u": seeded.user_id},
    )
    rows = (
      (
        await session.execute(
          text("SELECT document_key, version, method, company_id FROM legal_acceptances WHERE user_id = :u ORDER BY document_key"),
          {"u": seeded.user_id},
        )
      )
      .mappings()
      .all()
    )
    assert [dict(row) for row in rows] == [
      {"document_key": "dpa", "version": "2026-10-21", "method": "signup", "company_id": None},
      {"document_key": "terms", "version": "2026-03-05", "method": "signup", "company_id": None},
    ]


class TestUserPreferencesAnalyticsConsent:
  async def test_stores_the_persons_choice_and_when_it_was_made(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    async with as_user(session, seeded.user_id):
      await session.execute(
        text("""
          INSERT INTO user_preferences (user_id, analytics_consent, analytics_consent_at) VALUES (:u, true, now())
          ON CONFLICT (user_id) DO UPDATE SET analytics_consent = true, analytics_consent_at = now()
        """),
        {"u": seeded.user_id},
      )
      row = (
        await session.execute(text("SELECT analytics_consent, analytics_consent_at FROM user_preferences WHERE user_id = :u"), {"u": seeded.user_id})
      ).one()
    assert row.analytics_consent is True
    assert isinstance(row.analytics_consent_at, datetime)


class TestSetCompanyDataChoice:
  async def test_switches_ai_off_for_an_owner_with_who_decided_and_an_audit_row(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    result = await set_choice(session, owner.company_id, "ai", False, owner.user_id)
    assert {k: result.get(k) for k in ("ok", "unchanged", "key", "enabled", "previous_enabled")} == {
      "ok": True,
      "unchanged": False,
      "key": "ai",
      "enabled": False,
      "previous_enabled": True,
    }

    row = await config_row(session, owner.company_id, "ai")
    assert row is not None
    assert (row["enabled"], row["source"], row["decided_by"]) == (False, "company", owner.user_id)
    audit = await audit_rows(session, owner.company_id)
    assert len(audit) == 1
    assert (audit[0]["action"], audit[0]["user_id"], audit[0]["description"]) == ("INSERT", owner.user_id, "Switched data choice off: ai")
    new_state = audit[0]["new_state"]
    assert {k: new_state.get(k) for k in ("capability_key", "enabled", "source")} == {"capability_key": "ai", "enabled": False, "source": "company"}

  async def test_writes_nothing_when_the_choice_equals_the_default_or_the_stored_state(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    for key, enabled in (("ai", True), ("data:pooling", True), ("data:contribution", False)):
      result = await set_choice(session, owner.company_id, key, enabled, owner.user_id)
      assert (result.get("ok"), result.get("unchanged")) == (True, True)
    assert await config_row(session, owner.company_id, "ai") is None
    assert await audit_rows(session, owner.company_id) == []

    await set_choice(session, owner.company_id, "data:contribution", True, owner.user_id)
    result = await set_choice(session, owner.company_id, "data:contribution", True, owner.user_id)
    assert (result.get("ok"), result.get("unchanged")) == (True, True)
    assert len(await audit_rows(session, owner.company_id)) == 1

  async def test_turns_contribution_on_and_back_off_recording_the_update(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    on = await set_choice(session, owner.company_id, "data:contribution", True, owner.user_id)
    assert (on.get("ok"), on.get("previous_enabled")) == (True, False)
    off = await set_choice(session, owner.company_id, "data:contribution", False, owner.user_id)
    assert (off.get("ok"), off.get("unchanged"), off.get("previous_enabled")) == (True, False, True)
    row = await config_row(session, owner.company_id, "data:contribution")
    assert row is not None and row["enabled"] is False
    assert [r["action"] for r in await audit_rows(session, owner.company_id)] == ["INSERT", "UPDATE"]

  async def test_refuses_a_member_who_is_not_an_owner_or_admin_and_an_unknown_key(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    member_id = await insert_user(session)
    await insert_company_member(session, owner.company_id, member_id, "member")
    assert await set_choice(session, owner.company_id, "ai", False, member_id) == {"ok": False, "code": "DATA_CHOICE_ADMIN_REQUIRED"}
    assert await set_choice(session, owner.company_id, "package:payroll", False, owner.user_id) == {"ok": False, "code": "DATA_CHOICE_UNKNOWN"}
    assert await config_row(session, owner.company_id, "ai") is None

  async def test_lets_an_admin_decide(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    admin_id = await insert_user(session)
    await insert_company_member(session, owner.company_id, admin_id, "admin")
    result = await set_choice(session, owner.company_id, "data:pooling", False, admin_id)
    assert (result.get("ok"), result.get("enabled")) == (True, False)
