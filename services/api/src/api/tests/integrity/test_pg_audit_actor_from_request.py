"""Port of tests/pg/audit-actor-from-request.pg.test.ts (migration 20261031202000_audit_actor_from_request): a write
made for someone through a credential (an API key, MCP, a service account, a cron) is audited under the person it was
made for and the credential, not under the row's creator.

Accounted carried "who this service-role request acts for" in the x-accounted-actor header, which PostgREST handed the
transaction in `request.headers` and the kept public.service_request_actor() read under the service_role. Fortknox has
no PostgREST and no roles (PLAN 4.1 step 4): the API's own request context names the person and the credential in
`app.user_id` / `app.actor_type` / `app.actor_label` (api.common.db.DBContext), which write_audit_log and
write_sie_header_audit read before they fall back on service_request_actor (which here names only
DBContext.acting_user_id, 0017_audit_acting_user). So "a service-role request acting for X with credential C" is a DBContext naming X and C, and the
actor an RPC was handed is api.bookkeeping.actor_context.run_with_actor around commit_journal_entry.

The four header-hygiene cases run against the kept SQL as written: `request.headers` set the way PostgREST set it, with
no session or with a signed-in one, and cleared after the request's block since the test is one transaction.

Dropped under PLAN 4.1 step 4: 'service_request_actor is not callable by anon or authenticated' (EXECUTE grants).
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.common.db import DBContext, set_session_context
from api.common.db.context import ActorType
from api.tests.fixtures.pg import (
  Seeded,
  as_user,
  insert_balanced_lines,
  insert_company,
  insert_company_member,
  insert_draft_journal_entry,
  insert_user,
  seed_company,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# The header src/lib/supabase/actor-header.ts names (ACTOR_HEADER); the kept service_request_actor() reads this key.
ACTOR_HEADER = "x-accounted-actor"
SERVICE_ACCOUNT: Literal["service_account"] = "service_account"


@dataclass(frozen=True, slots=True)
class CompanyWithSettings:
  creator_id: UUID
  admin_id: UUID
  company_id: UUID
  settings_id: UUID


async def company_with_settings(session: AsyncSession) -> CompanyWithSettings:
  """A company whose settings row was created by its owner, plus an admin who did not create it."""
  creator_id = await insert_user(session)
  company_id = await insert_company(session, creator_id)
  await insert_company_member(session, company_id, creator_id, "owner")
  admin_id = await insert_user(session)
  await insert_company_member(session, company_id, admin_id, "admin")
  settings_id = (
    await session.execute(text("INSERT INTO company_settings (user_id, company_id) VALUES (:u, :c) RETURNING id"), {"u": creator_id, "c": company_id})
  ).scalar_one()
  return CompanyWithSettings(creator_id, admin_id, company_id, settings_id)


async def audit_actors(session: AsyncSession, table: str, record_id: UUID, action: str) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT action, user_id, actor_id, actor_type, actor_label FROM audit_log
       WHERE table_name = :t AND record_id = :r AND action = :a
       ORDER BY created_at, id
    """),
    {"t": table, "r": record_id, "a": action},
  )
  return [dict(r) for r in rows.mappings()]


def actor_row(action: str, user_id: UUID, actor_type: str, actor_label: str | None) -> dict[str, Any]:
  return {"action": action, "user_id": user_id, "actor_id": user_id, "actor_type": actor_type, "actor_label": actor_label}


@asynccontextmanager
async def acting_for(session: AsyncSession, user_id: UUID | None, actor_type: ActorType, label: str) -> AsyncIterator[None]:
  """A request a credential makes for `user_id` (None: for no one, a cron): what the header named in Accounted."""
  await set_session_context(session, DBContext(user_id=user_id, actor_type=actor_type, actor_label=label))
  try:
    yield
  finally:
    await set_session_context(session, DBContext())


async def _set_headers(session: AsyncSession, headers: str) -> None:
  await session.execute(text("SELECT set_config('request.headers', :h, true)"), {"h": headers})


@asynccontextmanager
async def request_headers(session: AsyncSession, headers: dict[str, str]) -> AsyncIterator[None]:
  await _set_headers(session, json.dumps(headers))
  try:
    yield
  finally:
    await _set_headers(session, "")


def actor_header(actor_type: ActorType, label: str, user_id: UUID | None = None) -> dict[str, str]:
  """The headers Accounted's service-role client sent inside runWithActor(actor) (actorHeaderValue's JSON)."""
  value: dict[str, str] = {"type": actor_type}
  if user_id is not None:
    value["user_id"] = str(user_id)
  value["label"] = label
  return {ACTOR_HEADER: json.dumps(value, separators=(",", ":")), "user-agent": "supabase-js-node"}


async def lock_through(session: AsyncSession, company_id: UUID, day: str) -> int:
  """Move the lock date (an ISO day), as the TS's UPDATE of bookkeeping_locked_through."""
  result = await session.execute(
    text("UPDATE company_settings SET bookkeeping_locked_through = :d WHERE company_id = :c RETURNING id"), {"d": date.fromisoformat(day), "c": company_id}
  )
  return len(result.all())


async def draft_with_member(session: AsyncSession, amount: int) -> tuple[Seeded, UUID, UUID]:
  seeded = await seed_company(session)
  entry_id = await insert_draft_journal_entry(session, seeded)
  await insert_balanced_lines(session, entry_id, amount)
  member_id = await insert_user(session)
  await insert_company_member(session, seeded.company_id, member_id, "member")
  return seeded, entry_id, member_id


class TestAuditLogNamesThePersonACredentialActsFor:
  async def test_an_mcp_connector_moving_the_lock_date_for_an_admin_names_the_admin_and_the_connector(self, session: AsyncSession) -> None:
    c = await company_with_settings(session)

    async with acting_for(session, c.admin_id, "mcp_oauth", "Claude (Anthropic)"):
      assert await lock_through(session, c.company_id, "2026-03-31") == 1

    assert await audit_actors(session, "company_settings", c.settings_id, "UPDATE") == [actor_row("UPDATE", c.admin_id, "mcp_oauth", "Claude (Anthropic)")]
    assert c.creator_id != c.admin_id

  async def test_an_api_keys_delete_of_a_colleagues_supplier_names_the_keys_owner_with_a_swedish_key_name_intact(self, session: AsyncSession) -> None:
    c = await company_with_settings(session)
    supplier_id = uuid4()
    await session.execute(
      text("INSERT INTO suppliers (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Leverantör AB')"),
      {"id": supplier_id, "u": c.creator_id, "c": c.company_id},
    )

    async with acting_for(session, c.admin_id, "api_key", "Lagerskript åt Åsa 🚀"):
      deleted = await session.execute(text("DELETE FROM suppliers WHERE id = :id RETURNING id"), {"id": supplier_id})
      assert len(deleted.all()) == 1

    assert await audit_actors(session, "suppliers", supplier_id, "DELETE") == [actor_row("DELETE", c.admin_id, "api_key", "Lagerskript åt Åsa 🚀")]

  async def test_a_service_account_names_its_sponsor_and_the_account(self, session: AsyncSession) -> None:
    c = await company_with_settings(session)

    async with acting_for(session, c.admin_id, SERVICE_ACCOUNT, "Nattlig synk"):
      await lock_through(session, c.company_id, "2026-04-30")

    assert await audit_actors(session, "company_settings", c.settings_id, "UPDATE") == [actor_row("UPDATE", c.admin_id, SERVICE_ACCOUNT, "Nattlig synk")]

  async def test_a_cron_run_names_itself_and_keeps_the_row_user_id_it_acts_for_no_one(self, session: AsyncSession) -> None:
    c = await company_with_settings(session)

    async with acting_for(session, None, "cron", "bank.sync"):
      await lock_through(session, c.company_id, "2026-05-31")

    assert await audit_actors(session, "company_settings", c.settings_id, "UPDATE") == [actor_row("UPDATE", c.creator_id, "cron", "bank.sync")]

  async def test_write_sie_header_audit_an_mcp_commit_of_a_colleagues_draft_names_the_member_who_approved_it(self, session: AsyncSession) -> None:
    seeded, entry_id, member_id = await draft_with_member(session, 1250)

    # The RPC is called the way the engine calls it inside the scope: with the actor, so its own settings name the
    # credential.
    async with acting_for(session, member_id, "mcp_oauth", "Claude (Anthropic)"):
      committed = await run_with_actor(
        CommitActor("mcp_oauth", "Claude (Anthropic)"), lambda: commit_journal_entry(session, seeded.company_id, entry_id, "api_key")
      )
    assert committed["voucher_number"] > 0

    assert await audit_actors(session, "journal_entries", entry_id, "COMMIT") == [actor_row("COMMIT", member_id, "mcp_oauth", "Claude (Anthropic)")]

  async def test_the_credential_the_rpc_was_handed_wins_over_the_requests_the_person_comes_from_the_request(self, session: AsyncSession) -> None:
    seeded, entry_id, member_id = await draft_with_member(session, 400)

    async with acting_for(session, member_id, "api_key", "Integration"):
      await run_with_actor(CommitActor(SERVICE_ACCOUNT, "Lager"), lambda: commit_journal_entry(session, seeded.company_id, entry_id))

    assert await audit_actors(session, "journal_entries", entry_id, "COMMIT") == [actor_row("COMMIT", member_id, SERVICE_ACCOUNT, "Lager")]

  async def test_an_rpc_handed_no_actor_takes_the_credential_from_the_request_too(self, session: AsyncSession) -> None:
    seeded, entry_id, member_id = await draft_with_member(session, 300)

    async with acting_for(session, member_id, "api_key", "Integration"):
      await commit_journal_entry(session, seeded.company_id, entry_id)

    assert await audit_actors(session, "journal_entries", entry_id, "COMMIT") == [actor_row("COMMIT", member_id, "api_key", "Integration")]

  async def test_a_signed_in_users_request_cannot_name_someone_else_the_session_decides(self, session: AsyncSession) -> None:
    c = await company_with_settings(session)

    async with as_user(session, c.admin_id, c.company_id), request_headers(session, actor_header(SERVICE_ACCOUNT, "Förfalskad", c.creator_id)):
      await lock_through(session, c.company_id, "2026-06-30")

    assert await audit_actors(session, "company_settings", c.settings_id, "UPDATE") == [actor_row("UPDATE", c.admin_id, "user", None)]

  async def test_only_the_service_role_may_name_someone_a_request_without_a_session_in_any_other_role_is_ignored(self, session: AsyncSession) -> None:
    c = await company_with_settings(session)

    # A direct connection (a worker, a migration): no session, and not the service_role. Without the role gate in
    # service_request_actor the header would name the admin here.
    async with request_headers(session, actor_header("api_key", "Integration", c.admin_id)):
      await lock_through(session, c.company_id, "2026-08-31")

    assert await audit_actors(session, "company_settings", c.settings_id, "UPDATE") == [actor_row("UPDATE", c.creator_id, "user", None)]

  async def test_an_unreadable_header_never_blocks_the_write_nobody_is_named_and_the_row_user_id_stands_in(self, session: AsyncSession) -> None:
    c = await company_with_settings(session)

    bad = ['{"type":"api_key","user_id":', '"just a string"', '{"type":"root","user_id":"not-a-uuid","label":"x"}']
    for value, day in zip(bad, ["2026-01-31", "2026-02-28", "2026-03-31"], strict=True):
      async with request_headers(session, {ACTOR_HEADER: value}):
        await lock_through(session, c.company_id, day)

    rows = await audit_actors(session, "company_settings", c.settings_id, "UPDATE")
    assert rows == [actor_row("UPDATE", c.creator_id, "user", None)] * 3

  async def test_a_request_without_the_header_is_unchanged_the_row_user_id_stands_in(self, session: AsyncSession) -> None:
    c = await company_with_settings(session)

    async with request_headers(session, {"user-agent": "cron"}):
      await lock_through(session, c.company_id, "2026-07-31")

    assert await audit_actors(session, "company_settings", c.settings_id, "UPDATE") == [actor_row("UPDATE", c.creator_id, "user", None)]


class TestAuditLogNamesWhoAWriteWithoutASessionUserActsFor:
  """app.acting_user_id (revision 0017): Accounted's actor header on a service-role write, as attest-service.ts uses it."""

  async def test_the_person_acted_for_is_audited_with_the_requests_credential(self, session: AsyncSession) -> None:
    c = await company_with_settings(session)

    await set_session_context(session, DBContext(acting_user_id=c.admin_id, actor_type="api_key", actor_label="Integration"))
    await lock_through(session, c.company_id, "2026-01-31")
    acted_for = actor_row("UPDATE", c.admin_id, "api_key", "Integration")
    assert await audit_actors(session, "company_settings", c.settings_id, "UPDATE") == [acted_for]

    await set_session_context(session, DBContext())
    await lock_through(session, c.company_id, "2026-02-28")

    # Both rows carry the transaction's created_at, so their order says nothing.
    rows = await audit_actors(session, "company_settings", c.settings_id, "UPDATE")
    assert sorted(rows, key=lambda row: row["actor_type"]) == [acted_for, actor_row("UPDATE", c.creator_id, "user", None)]

  async def test_a_session_user_wins_over_the_person_acted_for(self, session: AsyncSession) -> None:
    c = await company_with_settings(session)

    await set_session_context(session, DBContext(user_id=c.admin_id, acting_user_id=c.creator_id))
    await lock_through(session, c.company_id, "2026-01-31")

    assert await audit_actors(session, "company_settings", c.settings_id, "UPDATE") == [actor_row("UPDATE", c.admin_id, "user", None)]

  async def test_the_person_acted_for_is_no_session_user(self, session: AsyncSession) -> None:
    await set_session_context(session, DBContext(acting_user_id=uuid4()))
    assert (await session.execute(text("SELECT app.current_user_id()"))).scalar_one() is None
