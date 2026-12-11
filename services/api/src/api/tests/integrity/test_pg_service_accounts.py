"""Port of tests/pg/service-accounts.pg.test.ts: service accounts with a human sponsor (Accounted migrations
20261016120000, 20261016120100, 20261016120200).

Locks in:
- a service account needs an owner or admin sponsor, is created and revoked only by an owner or admin, and changes
  once: its revocation;
- its keys belong to the sponsor (user_id) and the account's company, can only be minted through
  create_service_account_key, and keep both;
- validate_and_increment_api_key answers a service-account key with the account's id and name and exactly its
  company, and refuses it while the account is suspended (sponsor demoted or gone) or revoked;
  service_account_key_refusal names the suspension;
- revoking the account revokes its keys, and both land in audit_log with the acting credential;
- every actor-type CHECK takes 'service_account' and is validated.

In Fortknox the four write RPCs and validate_and_increment_api_key are Python ports (api.api_keys.service_accounts,
api.api_keys.service; python_service), called as the service role called them: on a session with no user. Their
refusals the SQL raised before writing (SERVICE_ACCOUNT_ADMIN_REQUIRED, _KEY_LIMIT, _SUSPENDED, _REVOKED) are
ServiceAccountRpcError with the same message; the kept triggers (service_accounts_guard, api_keys_guard_service_account,
service_accounts_revoke_keys, the audit trigger) and service_account_key_refusal run as in Accounted. The audit rows of
one test share created_at (one transaction): each RPC writes in a savepoint of its own, so xmin orders them.

Not ported, under PLAN 4.1 step 4 (no RLS, no database roles): the session INSERT into service_accounts refused by RLS
and the EXECUTE grants case. The RLS read case runs through the read gate of the service-account doors
(assert_can_manage_service_accounts): owner and admin pass, a member does not. The SIE actor-list case waits for
import_export's import_sie_chunk and replace_sie_import_job ports.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.api_keys.service import validate_and_increment_api_key
from api.api_keys.service_accounts import (
  CallerActor,
  ServiceAccountCaller,
  ServiceAccountFailure,
  ServiceAccountRpcError,
  assert_can_manage_service_accounts,
  create_service_account_key_rpc,
  create_service_account_rpc,
  revoke_service_account_key_rpc,
  revoke_service_account_rpc,
)
from api.bookkeeping import journal_rpc
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.tests.fixtures.pg import (
  Seeded,
  as_user,
  insert_balanced_lines,
  insert_company,
  insert_company_member,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_user,
  refused,
  scalar,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Company:
  def __init__(self, owner_id: UUID, admin_id: UUID, member_id: UUID, company_id: UUID) -> None:
    self.owner_id, self.admin_id, self.member_id, self.company_id = owner_id, admin_id, member_id, company_id


async def seed_account_company(session: AsyncSession) -> Company:
  owner_id = await insert_user(session)
  company_id = await insert_company(session, owner_id)
  await insert_company_member(session, company_id, owner_id, "owner")
  admin_id = await insert_user(session)
  await insert_company_member(session, company_id, admin_id, "admin")
  member_id = await insert_user(session)
  await insert_company_member(session, company_id, member_id, "member")
  return Company(owner_id, admin_id, member_id, company_id)


async def create_account(
  session: AsyncSession,
  *,
  company_id: UUID,
  sponsor_id: UUID,
  created_by: UUID,
  name: str | None = None,
  actor_type: str | None = None,
  actor_label: str | None = None,
) -> dict[str, Any]:
  row = await create_service_account_rpc(
    session,
    company_id=company_id,
    name=name if name is not None else f"Integration {uuid4().hex[:8]}",
    sponsor_user_id=sponsor_id,
    created_by=created_by,
    actor_type=actor_type,
    actor_label=actor_label,
  )
  return dict(row)


def fake_hash() -> str:
  return uuid4().hex + uuid4().hex


async def mint_key(
  session: AsyncSession, *, company_id: UUID, account_id: UUID, created_by: UUID, read_only: bool = False, scopes: list[str] | None = None
) -> tuple[UUID, str]:
  key_hash = fake_hash()
  key_id = await create_service_account_key_rpc(
    session,
    company_id=company_id,
    service_account_id=account_id,
    key_hash=key_hash,
    key_prefix="gnubok_sk_abcdefgh",
    name="Nattlig synk",
    scopes=scopes if scopes is not None else ["invoices:read", "invoices:write"],
    mode="live",
    read_only=read_only,
    sod_acknowledged_at=None,
    created_by=created_by,
    actor_type="api_key",
    actor_label="Admin key",
  )
  return key_id, key_hash


VALIDATE_FIELDS = ("user_id", "company_id", "allowed_company_ids", "read_only_company_ids", "service_account_id", "service_account_name")


async def validate(session: AsyncSession, key_hash: str) -> list[dict[str, Any]]:
  row = await validate_and_increment_api_key(session, key_hash)
  return [] if row is None else [{k: row[k] for k in VALIDATE_FIELDS}]


async def refusal(session: AsyncSession, key_hash: str) -> str | None:
  return await scalar(session, "SELECT public.service_account_key_refusal(:h)", h=key_hash)


async def audit_rows(session: AsyncSession, table: str, record_id: Any, columns: str, action: str | None = None) -> list[dict[str, Any]]:
  rows = (
    (
      await session.execute(
        text(
          f"SELECT {columns} FROM audit_log WHERE table_name = :t AND record_id = :id"
          + (" AND action = :a" if action else "")
          + " ORDER BY created_at, xmin::text::bigint"
        ),
        {"t": table, "id": record_id, "a": action},
      )
    )
    .mappings()
    .all()
  )
  return [dict(r) for r in rows]


class TestServiceAccounts:
  async def test_creates_an_account_sponsored_by_an_owner_or_admin_attributed_to_the_acting_credential(self, session: AsyncSession) -> None:
    c = await seed_account_company(session)
    account = await create_account(
      session,
      company_id=c.company_id,
      name="  Nattlig fakturasynk  ",
      sponsor_id=c.admin_id,
      created_by=c.owner_id,
      actor_type="api_key",
      actor_label="Ägarens nyckel",
    )
    assert {k: account[k] for k in ("company_id", "name", "sponsor_user_id", "created_by", "revoked_at", "revoked_by")} == {
      "company_id": c.company_id,
      "name": "Nattlig fakturasynk",
      "sponsor_user_id": c.admin_id,
      "created_by": c.owner_id,
      "revoked_at": None,
      "revoked_by": None,
    }
    assert await audit_rows(session, "service_accounts", account["id"], "action, user_id, company_id, actor_type, actor_label") == [
      {"action": "INSERT", "user_id": c.owner_id, "company_id": c.company_id, "actor_type": "api_key", "actor_label": "Ägarens nyckel"}
    ]

  async def test_refuses_a_member_or_outsider_sponsor_a_non_admin_creator_and_a_second_live_account_with_the_same_name(self, session: AsyncSession) -> None:
    c = await seed_account_company(session)
    outsider = await insert_user(session)

    for sponsor in (c.member_id, outsider):
      async with refused(session, match="SERVICE_ACCOUNT_SPONSOR_INVALID"):
        await create_account(session, company_id=c.company_id, sponsor_id=sponsor, created_by=c.owner_id)
    with pytest.raises(ServiceAccountRpcError, match="SERVICE_ACCOUNT_ADMIN_REQUIRED"):
      await create_account(session, company_id=c.company_id, sponsor_id=c.owner_id, created_by=c.member_id)

    await create_account(session, company_id=c.company_id, name="Synk", sponsor_id=c.owner_id, created_by=c.owner_id)
    async with refused(session) as duplicate:
      await create_account(session, company_id=c.company_id, name="SYNK", sponsor_id=c.owner_id, created_by=c.owner_id)
    assert duplicate.sqlstate == "23505"

  async def test_lets_admins_read_accounts_but_not_other_members(self, session: AsyncSession) -> None:
    c = await seed_account_company(session)
    await create_account(session, company_id=c.company_id, sponsor_id=c.admin_id, created_by=c.owner_id)

    def caller(user_id: UUID) -> ServiceAccountCaller:
      return ServiceAccountCaller(user_id=str(user_id), scopes=["service_accounts:manage"], service_account=None, actor=CallerActor(type="user", label=None))

    assert await assert_can_manage_service_accounts(session, c.company_id, caller(c.owner_id)) is None
    assert await assert_can_manage_service_accounts(session, c.company_id, caller(c.admin_id)) is None
    assert isinstance(await assert_can_manage_service_accounts(session, c.company_id, caller(c.member_id)), ServiceAccountFailure)

  async def test_mints_keys_that_belong_to_the_sponsor_and_the_company_and_only_through_the_rpc(self, session: AsyncSession) -> None:
    c = await seed_account_company(session)
    account = await create_account(session, company_id=c.company_id, sponsor_id=c.admin_id, created_by=c.owner_id)
    key_id, _ = await mint_key(session, company_id=c.company_id, account_id=account["id"], created_by=c.owner_id)

    row = (
      (await session.execute(text("SELECT user_id, company_id, service_account_id, name, scopes, revoked_at FROM api_keys WHERE id = :id"), {"id": key_id}))
      .mappings()
      .one()
    )
    assert dict(row) == {
      "user_id": c.admin_id,
      "company_id": c.company_id,
      "service_account_id": account["id"],
      "name": "Nattlig synk",
      "scopes": ["invoices:read", "invoices:write"],
      "revoked_at": None,
    }
    allowlist = (await session.execute(text("SELECT company_id, access FROM api_key_companies WHERE api_key_id = :id"), {"id": key_id})).all()
    assert [tuple(r) for r in allowlist] == [(c.company_id, "write")]

    insert = text("""
      INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, name, scopes, service_account_id)
      VALUES (:u, :c, :h, 'gnubok_sk_x', 'x', '{invoices:read}', :sa)
    """)
    # A user session never mints one, not even the sponsor for their own id.
    async with as_user(session, c.admin_id, c.company_id):
      async with refused(session) as from_session:
        await session.execute(insert, {"u": c.admin_id, "c": c.company_id, "h": fake_hash(), "sa": account["id"]})
    assert from_session.sqlstate == "42501"

    # Not for another user, even through the service role.
    async with refused(session, match="belongs to its sponsor and its company"):
      await session.execute(insert, {"u": c.owner_id, "c": c.company_id, "h": fake_hash(), "sa": account["id"]})

    # The account, sponsor and company of a key are fixed.
    async with refused(session, match="service_account_id is fixed"):
      await session.execute(text("UPDATE api_keys SET service_account_id = NULL WHERE id = :id"), {"id": key_id})
    async with refused(session, match="keeps its sponsor and company"):
      await session.execute(text("UPDATE api_keys SET user_id = :u WHERE id = :id"), {"id": key_id, "u": c.owner_id})

  async def test_caps_an_account_at_five_live_keys(self, session: AsyncSession) -> None:
    c = await seed_account_company(session)
    account = await create_account(session, company_id=c.company_id, sponsor_id=c.owner_id, created_by=c.owner_id)
    for _ in range(5):
      await mint_key(session, company_id=c.company_id, account_id=account["id"], created_by=c.owner_id)
    with pytest.raises(ServiceAccountRpcError, match="SERVICE_ACCOUNT_KEY_LIMIT"):
      await mint_key(session, company_id=c.company_id, account_id=account["id"], created_by=c.owner_id)

  async def test_validates_a_key_as_the_account_in_exactly_its_company_read_only_when_minted_so(self, session: AsyncSession) -> None:
    c = await seed_account_company(session)
    # The sponsor also owns another company: the key must never reach it.
    other_company = await insert_company(session, c.admin_id)
    await insert_company_member(session, other_company, c.admin_id, "owner")

    account = await create_account(session, company_id=c.company_id, name="Läsande agent", sponsor_id=c.admin_id, created_by=c.owner_id)
    key_id, key_hash = await mint_key(session, company_id=c.company_id, account_id=account["id"], created_by=c.owner_id, read_only=True)

    assert await validate(session, key_hash) == [
      {
        "user_id": c.admin_id,
        "company_id": c.company_id,
        "allowed_company_ids": [c.company_id],
        "read_only_company_ids": [c.company_id],
        "service_account_id": account["id"],
        "service_account_name": "Läsande agent",
      }
    ]

    # Removing the allowlist row does not widen the key's reach.
    await session.execute(text("DELETE FROM api_key_companies WHERE api_key_id = :id"), {"id": key_id})
    [row] = await validate(session, key_hash)
    assert (row["allowed_company_ids"], row["read_only_company_ids"]) == ([c.company_id], None)
    assert await refusal(session, key_hash) is None

  async def test_suspends_the_account_while_its_sponsor_is_not_an_owner_or_admin_and_resumes_when_they_are_again(self, session: AsyncSession) -> None:
    c = await seed_account_company(session)
    account = await create_account(session, company_id=c.company_id, sponsor_id=c.admin_id, created_by=c.owner_id)
    _, key_hash = await mint_key(session, company_id=c.company_id, account_id=account["id"], created_by=c.owner_id)
    assert len(await validate(session, key_hash)) == 1

    set_role = text("UPDATE company_members SET role = :r WHERE company_id = :c AND user_id = :u")
    await session.execute(set_role, {"r": "member", "c": c.company_id, "u": c.admin_id})
    assert await validate(session, key_hash) == []
    assert await refusal(session, key_hash) == "SERVICE_ACCOUNT_SUSPENDED"
    with pytest.raises(ServiceAccountRpcError, match="SERVICE_ACCOUNT_SUSPENDED"):
      await mint_key(session, company_id=c.company_id, account_id=account["id"], created_by=c.owner_id)

    await session.execute(set_role, {"r": "admin", "c": c.company_id, "u": c.admin_id})
    assert len(await validate(session, key_hash)) == 1

    # A sponsor who leaves the company suspends it too.
    await session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": c.company_id, "u": c.admin_id})
    assert await validate(session, key_hash) == []
    assert await refusal(session, key_hash) == "SERVICE_ACCOUNT_SUSPENDED"

  async def test_answers_no_refusal_for_a_person_key_or_an_unknown_hash(self, session: AsyncSession) -> None:
    c = await seed_account_company(session)
    key_hash = fake_hash()
    await session.execute(
      text("""
        INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, name, scopes)
        VALUES (:u, :c, :h, 'gnubok_sk_p', 'Person', '{invoices:read}')
      """),
      {"u": c.owner_id, "c": c.company_id, "h": key_hash},
    )
    [row] = await validate(session, key_hash)
    assert (row["user_id"], row["service_account_id"], row["service_account_name"]) == (c.owner_id, None, None)
    assert await refusal(session, key_hash) is None
    assert await refusal(session, fake_hash()) is None

  async def test_revokes_the_keys_with_the_account_finally_and_idempotently_and_audits_both(self, session: AsyncSession) -> None:
    c = await seed_account_company(session)
    account = await create_account(session, company_id=c.company_id, sponsor_id=c.admin_id, created_by=c.owner_id)
    _, hash_a = await mint_key(session, company_id=c.company_id, account_id=account["id"], created_by=c.owner_id)
    _, hash_b = await mint_key(session, company_id=c.company_id, account_id=account["id"], created_by=c.owner_id)

    with pytest.raises(ServiceAccountRpcError, match="SERVICE_ACCOUNT_ADMIN_REQUIRED"):
      await revoke_service_account_rpc(session, company_id=c.company_id, service_account_id=account["id"], revoked_by=c.member_id)

    revoked = await revoke_service_account_rpc(
      session, company_id=c.company_id, service_account_id=account["id"], revoked_by=c.owner_id, actor_type="api_key", actor_label="Ägarens nyckel"
    )
    assert revoked is not None
    assert (revoked["id"], revoked["revoked_by"]) == (account["id"], c.owner_id)
    assert revoked["revoked_at"] is not None

    keys = (await session.execute(text("SELECT revoked_at FROM api_keys WHERE service_account_id = :sa"), {"sa": account["id"]})).scalars().all()
    assert all(k == revoked["revoked_at"] for k in keys)
    assert await validate(session, hash_a) == []
    assert await validate(session, hash_b) == []
    assert await refusal(session, hash_a) is None

    # Idempotent, final, and no new keys.
    again = await revoke_service_account_rpc(session, company_id=c.company_id, service_account_id=account["id"], revoked_by=c.owner_id)
    assert again is not None
    assert again["revoked_at"] == revoked["revoked_at"]
    async with refused(session, match="revoked service account is final"):
      await session.execute(text("UPDATE service_accounts SET revoked_at = NULL, revoked_by = NULL WHERE id = :id"), {"id": account["id"]})
    with pytest.raises(ServiceAccountRpcError, match="SERVICE_ACCOUNT_REVOKED"):
      await mint_key(session, company_id=c.company_id, account_id=account["id"], created_by=c.owner_id)

    audit = await audit_rows(session, "service_accounts", account["id"], "action, user_id, actor_type, actor_label")
    assert [r["action"] for r in audit] == ["INSERT", "UPDATE"]
    assert audit[1] == {"action": "UPDATE", "user_id": c.owner_id, "actor_type": "api_key", "actor_label": "Ägarens nyckel"}

    # A revoked account's name is free again.
    renamed = await create_account(session, company_id=c.company_id, name=account["name"], sponsor_id=c.owner_id, created_by=c.owner_id)
    assert renamed["name"] == account["name"]

  async def test_refuses_any_change_but_the_revocation_and_a_revoked_account_at_creation(self, session: AsyncSession) -> None:
    c = await seed_account_company(session)
    account = await create_account(session, company_id=c.company_id, sponsor_id=c.admin_id, created_by=c.owner_id)
    async with refused(session, match="only change a service account takes is its revocation"):
      await session.execute(text("UPDATE service_accounts SET name = 'Annat' WHERE id = :id"), {"id": account["id"]})
    async with refused(session, match="only change a service account takes is its revocation"):
      await session.execute(text("UPDATE service_accounts SET sponsor_user_id = :u WHERE id = :id"), {"id": account["id"], "u": c.owner_id})
    async with refused(session, match="cannot be revoked"):
      await session.execute(
        text("""
          INSERT INTO service_accounts (company_id, name, sponsor_user_id, created_by, revoked_at)
          VALUES (:c, 'Redan återkallad', :u, :u, now())
        """),
        {"c": c.company_id, "u": c.owner_id},
      )

  async def test_revokes_one_key_of_an_account_idempotently_and_nothing_outside_it(self, session: AsyncSession) -> None:
    c = await seed_account_company(session)
    account = await create_account(session, company_id=c.company_id, sponsor_id=c.owner_id, created_by=c.owner_id)
    other = await create_account(session, company_id=c.company_id, sponsor_id=c.owner_id, created_by=c.owner_id)
    key_id, key_hash = await mint_key(session, company_id=c.company_id, account_id=account["id"], created_by=c.owner_id)
    other_key_id, other_hash = await mint_key(session, company_id=c.company_id, account_id=other["id"], created_by=c.owner_id)

    async def revoke(api_key_id: UUID, account_id: UUID) -> Any:
      return await revoke_service_account_key_rpc(
        session,
        company_id=c.company_id,
        service_account_id=account_id,
        api_key_id=api_key_id,
        revoked_by=c.owner_id,
        actor_type="api_key",
        actor_label="Ägarens nyckel",
      )

    # Another account's key through this account: not found, untouched.
    assert await revoke(other_key_id, account["id"]) is None
    assert len(await validate(session, other_hash)) == 1

    first = await revoke(key_id, account["id"])
    assert first is not None
    assert await revoke(key_id, account["id"]) == first
    assert await validate(session, key_hash) == []

    assert await audit_rows(session, "api_keys", key_id, "actor_type, actor_label", action="UPDATE") == [
      {"actor_type": "api_key", "actor_label": "Ägarens nyckel"}
    ]


class TestActorTypeServiceAccount:
  async def test_is_in_every_actor_type_check_and_each_is_validated(self, session: AsyncSession) -> None:
    rows = (
      (
        await session.execute(
          text("""
            SELECT conname, convalidated, pg_get_constraintdef(oid) AS def
              FROM pg_constraint
             WHERE conname IN (
               'journal_entries_committed_actor_type_check',
               'pending_operations_actor_type_check',
               'audit_log_actor_type_check',
               'suggestion_log_actor_type_check',
               'journal_entry_rattelse_log_actor_type_check',
               'sie_imports_undo_actor_type_check'
             )
             ORDER BY conname
          """)
        )
      )
      .mappings()
      .all()
    )
    assert [r["conname"] for r in rows] == [
      "audit_log_actor_type_check",
      "journal_entries_committed_actor_type_check",
      "journal_entry_rattelse_log_actor_type_check",
      "pending_operations_actor_type_check",
      "sie_imports_undo_actor_type_check",
      "suggestion_log_actor_type_check",
    ]
    for row in rows:
      assert row["convalidated"] is True, row["conname"]
      assert "'service_account'" in row["def"], row["conname"]
      assert "'agent_chat'" in row["def"], row["conname"]

  async def test_stamps_a_commit_by_a_service_account_on_the_entry_and_its_audit_row_acting_for_the_sponsor(self, session: AsyncSession) -> None:
    c = await seed_account_company(session)
    period_id = await insert_fiscal_period(session, c.owner_id, c.company_id)
    # The entry belongs to the key's user, which for a service account is its sponsor.
    entry_id = await insert_draft_journal_entry(session, Seeded(c.owner_id, c.company_id, period_id), user_id=c.admin_id)
    await insert_balanced_lines(session, entry_id)

    # CommitActorType lacks 'service_account' (the TS type has it since this migration): FOLLOWUPS, bookkeeping delta.
    actor = CommitActor("service_account", "Nattlig fakturasynk")  # type: ignore[arg-type]
    await run_with_actor(actor, lambda: journal_rpc.commit_journal_entry(session, c.company_id, entry_id, "api_key"))
    entry = (
      (
        await session.execute(
          text("SELECT user_id, commit_method, committed_actor_type, committed_actor_label FROM journal_entries WHERE id = :id"), {"id": entry_id}
        )
      )
      .mappings()
      .one()
    )
    assert dict(entry) == {
      "user_id": c.admin_id,
      "commit_method": "api_key",
      "committed_actor_type": "service_account",
      "committed_actor_label": "Nattlig fakturasynk",
    }
    audit = (
      (await session.execute(text("SELECT user_id, actor_type, actor_label FROM audit_log WHERE record_id = :id AND action = 'COMMIT'"), {"id": entry_id}))
      .mappings()
      .all()
    )
    assert [dict(a) for a in audit] == [{"user_id": c.admin_id, "actor_type": "service_account", "actor_label": "Nattlig fakturasynk"}]

  async def test_still_refuses_an_actor_type_outside_the_list(self, session: AsyncSession) -> None:
    c = await seed_account_company(session)
    period_id = await insert_fiscal_period(session, c.owner_id, c.company_id)
    entry_id = await insert_draft_journal_entry(session, Seeded(c.owner_id, c.company_id, period_id), user_id=c.owner_id)
    await insert_balanced_lines(session, entry_id)
    with pytest.raises(journal_rpc.RpcError) as raised:
      await run_with_actor(CommitActor("robot", "x"), lambda: journal_rpc.commit_journal_entry(session, c.company_id, entry_id, "api_key"))  # type: ignore[arg-type]
    assert raised.value.code == "23514"

  @pytest.mark.needs_stub("function:import_sie_chunk, function:replace_sie_import_job, files:src/lib/bookkeeping/actor-context.ts")
  async def test_keeps_a_service_account_as_the_actor_of_an_sie_import_chunk_and_of_a_replacement_undo(self, session: AsyncSession) -> None:
    # The SQL spelled the list in both bodies; the Python ports take the actor from the commit actor type the
    # committed_actor_type CHECK lists, so the type carries all seven.
    from typing import get_args

    from api.bookkeeping.actor_context import CommitActorType

    assert set(get_args(CommitActorType.__value__)) == {"user", "api_key", "mcp_oauth", "cron", "system", "agent_chat", "service_account"}
