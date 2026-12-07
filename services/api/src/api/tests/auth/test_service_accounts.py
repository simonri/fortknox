"""Port of src/lib/service-accounts/__tests__/service.test.ts against the migrated database, plus the four write RPCs
the service called (create_service_account, create_service_account_key, revoke_service_account,
revoke_service_account_key; Accounted migration 20261016120000), whose Python ports live in the same module.

The TS test mocked the company_members, service_accounts and companies reads; here the rows are real, and the kept
triggers (service_accounts_guard, service_accounts_revoke_keys, api_keys_guard_service_account, the audit trigger)
run under the ports.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.api_keys.service import ApiKeyServiceAccount, hash_api_key
from api.api_keys.service_accounts import (
  CallerActor,
  MintKeyInput,
  ServiceAccountCaller,
  ServiceAccountFailure,
  ServiceAccountOk,
  ServiceAccountRpcError,
  assert_can_manage_service_accounts,
  create_service_account,
  get_service_account,
  list_service_accounts,
  mint_service_account_key,
  revoke_service_account,
  revoke_service_account_key,
  scopes_not_held,
  service_account_database_failure,
  summarize_service_accounts,
)
from api.api_keys.service_accounts_v1 import CreateServiceAccountBody, MintServiceAccountKeyBody, is_uuid
from api.common.zod import safe_parse
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def caller_for(user_id: UUID, *, scopes: list[str] | None = None, service_account: ApiKeyServiceAccount | None = None) -> ServiceAccountCaller:
  return ServiceAccountCaller(
    user_id=str(user_id),
    scopes=scopes if scopes is not None else ["service_accounts:manage", "invoices:read", "invoices:write", "reports:read"],
    service_account=service_account,
    actor=CallerActor(type="api_key", label="Admin key"),
  )


async def insert_account(session: AsyncSession, company_id: UUID, sponsor: UUID, *, name: str | None = None, revoked: bool = False) -> UUID:
  account_id = await scalar(
    session,
    "INSERT INTO service_accounts (company_id, name, sponsor_user_id, created_by) VALUES (:c, :n, :s, :s) RETURNING id",
    c=company_id,
    n=name or f"Konto {uuid4().hex[:6]}",
    s=sponsor,
  )
  if revoked:
    await session.execute(text("UPDATE service_accounts SET revoked_at = now(), revoked_by = :s WHERE id = :id"), {"s": sponsor, "id": account_id})
  return account_id


def ok[T](result: ServiceAccountOk[T] | ServiceAccountFailure) -> T:
  assert isinstance(result, ServiceAccountOk), result
  return result.value


class TestServiceAccountDatabaseFailure:
  def test_maps_a_refusal_raised_with_its_code_as_the_message_prefix(self) -> None:
    assert service_account_database_failure({"code": "55000", "message": "SERVICE_ACCOUNT_REVOKED: the service account is revoked"}) == ServiceAccountFailure(
      "SERVICE_ACCOUNT_REVOKED"
    )

  def test_maps_the_live_name_unique_violation(self) -> None:
    assert service_account_database_failure({"code": "23505", "message": "duplicate key value"}) == ServiceAccountFailure("SERVICE_ACCOUNT_NAME_TAKEN")

  def test_leaves_every_other_error_to_the_caller(self) -> None:
    assert service_account_database_failure({"code": "57014", "message": "canceling statement due to statement timeout"}) is None
    assert service_account_database_failure({"message": "SOMETHING_ELSE: x"}) is None
    assert service_account_database_failure(None) is None


class TestScopesNotHeld:
  def test_names_each_requested_scope_the_calling_key_lacks(self) -> None:
    assert scopes_not_held(["invoices:read", "payroll:write", "reports:read"], ["invoices:read"]) == ["payroll:write", "reports:read"]
    assert scopes_not_held(["invoices:read"], ["invoices:read", "invoices:write"]) == []


class Untouchable:
  """A session that must not be used."""

  def __getattr__(self, name: str) -> Any:
    raise AssertionError(f"the gate read the database ({name})")


@pytest.mark.asyncio
class TestAssertCanManageServiceAccounts:
  async def test_refuses_a_service_accounts_key_before_reading_anything(self) -> None:
    refusal = await assert_can_manage_service_accounts(
      Untouchable(),  # type: ignore[arg-type]
      uuid4(),
      caller_for(uuid4(), service_account=ApiKeyServiceAccount(id="sa-1", name="Synk")),
    )
    assert refusal == ServiceAccountFailure("SERVICE_ACCOUNT_KEY_NOT_PERMITTED", {"service_account_id": "sa-1"})

  async def test_lets_an_owner_or_admin_through_and_refuses_every_other_role(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    for role, allowed in (("owner", True), ("admin", True), ("member", False), ("viewer", False)):
      user_id = await insert_user(session)
      await insert_company_member(session, seeded.company_id, user_id, role)
      refusal = await assert_can_manage_service_accounts(session, seeded.company_id, caller_for(user_id))
      assert (refusal is None) is allowed, role
    outsider = await assert_can_manage_service_accounts(session, seeded.company_id, caller_for(uuid4()))
    assert outsider == ServiceAccountFailure("SERVICE_ACCOUNT_ADMIN_REQUIRED", {"required_roles": ["owner", "admin"]})


@pytest.mark.asyncio
class TestListServiceAccountsStatus:
  async def test_reports_suspended_for_a_demoted_or_departed_sponsor_and_for_an_archived_company(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    admin, demoted, departed = await insert_user(session), await insert_user(session), await insert_user(session)
    for user_id in (admin, demoted, departed):
      await insert_company_member(session, seeded.company_id, user_id, "admin")
    a = await insert_account(session, seeded.company_id, admin, name="a")
    b = await insert_account(session, seeded.company_id, demoted, name="b")
    c = await insert_account(session, seeded.company_id, departed, name="c")
    d = await insert_account(session, seeded.company_id, admin, name="d", revoked=True)
    await session.execute(text("UPDATE company_members SET role = 'member' WHERE company_id = :c AND user_id = :u"), {"c": seeded.company_id, "u": demoted})
    await session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": seeded.company_id, "u": departed})

    accounts = await list_service_accounts(session, seeded.company_id)
    by_id = {UUID(view.id): view.status for view in accounts}
    assert by_id == {a: "active", b: "suspended", c: "suspended", d: "revoked"}
    assert UUID(accounts[-1].id) == d

    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": seeded.company_id})
    archived = await list_service_accounts(session, seeded.company_id)
    assert next(view.status for view in archived if UUID(view.id) == a) == "suspended"


@pytest.mark.asyncio
class TestCreateServiceAccount:
  async def test_creates_an_account_sponsored_by_the_caller_and_audits_the_credential(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    async with as_user(session, seeded.user_id, seeded.company_id):
      view = ok(await create_service_account(session, seeded.company_id, caller_for(seeded.user_id), name="  Nattlig fakturasynk  "))
      assert await scalar(session, "SELECT current_setting('app.actor_type', true)") == "user"
    assert (view.name, view.sponsor_user_id, view.created_by, view.status) == ("Nattlig fakturasynk", str(seeded.user_id), str(seeded.user_id), "active")
    audit = (
      await session.execute(
        text("SELECT actor_type, actor_label FROM audit_log WHERE table_name = 'service_accounts' AND record_id = :id ORDER BY created_at DESC LIMIT 1"),
        {"id": UUID(view.id)},
      )
    ).one()
    assert (audit.actor_type, audit.actor_label) == ("api_key", "Admin key")

  async def test_refuses_a_caller_who_is_not_an_owner_or_admin(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    member = await insert_user(session)
    await insert_company_member(session, seeded.company_id, member, "member")
    assert await create_service_account(session, seeded.company_id, caller_for(member), name="x") == ServiceAccountFailure("SERVICE_ACCOUNT_ADMIN_REQUIRED")

  async def test_refuses_a_sponsor_who_is_not_an_owner_or_admin_through_the_guard(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    member = await insert_user(session)
    await insert_company_member(session, seeded.company_id, member, "member")
    result = await create_service_account(session, seeded.company_id, caller_for(seeded.user_id), name="x", sponsor_user_id=str(member))
    assert result == ServiceAccountFailure("SERVICE_ACCOUNT_SPONSOR_INVALID")
    # The refusal left the caller's transaction usable.
    assert await scalar(session, "SELECT count(*) FROM service_accounts WHERE company_id = :c", c=seeded.company_id) == 0

  async def test_a_live_name_is_taken_once_per_company(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    caller = caller_for(seeded.user_id)
    ok(await create_service_account(session, seeded.company_id, caller, name="Synk"))
    assert await create_service_account(session, seeded.company_id, caller, name="synk") == ServiceAccountFailure("SERVICE_ACCOUNT_NAME_TAKEN")

  async def test_a_company_has_at_most_25_live_accounts(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    for i in range(25):
      await insert_account(session, seeded.company_id, seeded.user_id, name=f"k{i}")
    assert await create_service_account(session, seeded.company_id, caller_for(seeded.user_id), name="k25") == ServiceAccountFailure("SERVICE_ACCOUNT_LIMIT")
    await session.execute(text("UPDATE service_accounts SET revoked_at = now(), revoked_by = :u WHERE name = 'k0'"), {"u": seeded.user_id})
    ok(await create_service_account(session, seeded.company_id, caller_for(seeded.user_id), name="k25"))


@pytest.mark.asyncio
class TestMintServiceAccountKey:
  async def test_mints_a_read_only_key_bound_to_the_sponsor_and_the_company_secret_shown_once(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    account_id = await insert_account(session, seeded.company_id, seeded.user_id, name="Synk")
    async with as_user(session, seeded.user_id, seeded.company_id):
      minted = ok(
        await mint_service_account_key(
          session, seeded.company_id, caller_for(seeded.user_id), account_id, MintKeyInput(scopes=["invoices:read", "invoices:read"], read_only=True)
        )
      )
      # The request's own user is back after the service path.
      assert await scalar(session, "SELECT current_setting('app.user_id', true)") == str(seeded.user_id)
    assert minted.secret.startswith("gnubok_sk_")
    assert (minted.key.name, minted.key.scopes, minted.key.mode, minted.key.access) == ("Synk", ["invoices:read"], "live", "read_only")
    assert minted.sod_acknowledged is False
    row = (
      await session.execute(text("SELECT user_id, company_id, key_hash, service_account_id FROM api_keys WHERE id = :k"), {"k": UUID(minted.key.id)})
    ).one()
    assert (row.user_id, row.company_id, row.key_hash, row.service_account_id) == (seeded.user_id, seeded.company_id, hash_api_key(minted.secret), account_id)

  async def test_refuses_what_the_calling_key_may_not_hand_out(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    account_id = await insert_account(session, seeded.company_id, seeded.user_id)
    caller = caller_for(seeded.user_id, scopes=["service_accounts:manage", "invoices:read"])
    mint = lambda scopes, **kw: mint_service_account_key(session, seeded.company_id, caller, account_id, MintKeyInput(scopes=scopes, **kw))  # noqa: E731
    assert await mint([]) == ServiceAccountFailure("API_KEY_SCOPE_INVALID", {"received": []})
    assert await mint(["nope:read"]) == ServiceAccountFailure("API_KEY_SCOPE_INVALID", {"received": ["nope:read"]})
    assert await mint(["service_accounts:manage"]) == ServiceAccountFailure("SERVICE_ACCOUNT_KEY_NOT_PERMITTED", {"scope": "service_accounts:manage"})
    assert await mint(["invoices:read", "invoices:write"]) == ServiceAccountFailure("SERVICE_ACCOUNT_SCOPE_NOT_HELD", {"not_held": ["invoices:write"]})

  async def test_a_stage_and_approve_pair_needs_the_acknowledgement(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    account_id = await insert_account(session, seeded.company_id, seeded.user_id)
    scopes = ["invoices:write", "pending_operations:approve"]
    caller = caller_for(seeded.user_id, scopes=scopes)
    refused = await mint_service_account_key(session, seeded.company_id, caller, account_id, MintKeyInput(scopes=scopes))
    assert isinstance(refused, ServiceAccountFailure)
    assert refused.code == "API_KEY_SOD_CONFLICT"
    minted = ok(await mint_service_account_key(session, seeded.company_id, caller, account_id, MintKeyInput(scopes=scopes, acknowledge_sod=True)))
    assert minted.sod_acknowledged is True
    row = (await session.execute(text("SELECT sod_acknowledged_at, sod_acknowledged_by FROM api_keys WHERE id = :k"), {"k": UUID(minted.key.id)})).one()
    assert row.sod_acknowledged_at is not None
    assert row.sod_acknowledged_by == seeded.user_id

  async def test_refuses_an_unknown_revoked_or_suspended_account_and_caps_live_keys_at_five(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    caller = caller_for(seeded.user_id)
    data = MintKeyInput(scopes=["invoices:read"])
    assert await mint_service_account_key(session, seeded.company_id, caller, uuid4(), data) == ServiceAccountFailure("SERVICE_ACCOUNT_NOT_FOUND")

    revoked = await insert_account(session, seeded.company_id, seeded.user_id, revoked=True)
    assert await mint_service_account_key(session, seeded.company_id, caller, revoked, data) == ServiceAccountFailure("SERVICE_ACCOUNT_REVOKED")

    sponsor = await insert_user(session)
    await insert_company_member(session, seeded.company_id, sponsor, "admin")
    suspended = await insert_account(session, seeded.company_id, sponsor)
    await session.execute(text("UPDATE company_members SET role = 'member' WHERE user_id = :u"), {"u": sponsor})
    assert await mint_service_account_key(session, seeded.company_id, caller, suspended, data) == ServiceAccountFailure("SERVICE_ACCOUNT_SUSPENDED")

    account_id = await insert_account(session, seeded.company_id, seeded.user_id)
    for _ in range(5):
      ok(await mint_service_account_key(session, seeded.company_id, caller, account_id, data))
    assert await mint_service_account_key(session, seeded.company_id, caller, account_id, data) == ServiceAccountFailure("SERVICE_ACCOUNT_KEY_LIMIT")

  async def test_rpc_refuses_an_empty_scope_list_with_its_own_error(self, session: AsyncSession) -> None:
    from api.api_keys.service_accounts import create_service_account_key_rpc

    seeded = await seed_company(session)
    with pytest.raises(ServiceAccountRpcError) as raised:
      await create_service_account_key_rpc(
        session,
        company_id=seeded.company_id,
        service_account_id=uuid4(),
        key_hash="h",
        key_prefix="p",
        name=None,
        scopes=[],
        mode=None,
        read_only=False,
        sod_acknowledged_at=None,
        created_by=seeded.user_id,
      )
    assert (raised.value.code, str(raised.value)) == ("22023", "create_service_account_key: at least one scope is required")


@pytest.mark.asyncio
class TestRevoke:
  async def test_revoking_an_account_revokes_its_keys_and_is_idempotent(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    caller = caller_for(seeded.user_id)
    account_id = await insert_account(session, seeded.company_id, seeded.user_id)
    minted = ok(await mint_service_account_key(session, seeded.company_id, caller, account_id, MintKeyInput(scopes=["invoices:read"])))

    first = ok(await revoke_service_account(session, seeded.company_id, caller, account_id))
    assert (first.status, first.revoked_by) == ("revoked", str(seeded.user_id))
    assert await scalar(session, "SELECT revoked_at IS NOT NULL FROM api_keys WHERE id = :k", k=UUID(minted.key.id)) is True
    again = ok(await revoke_service_account(session, seeded.company_id, caller, account_id))
    assert again.revoked_at == first.revoked_at

    missing = uuid4()
    assert await revoke_service_account(session, seeded.company_id, caller, missing) == ServiceAccountFailure(
      "SERVICE_ACCOUNT_NOT_FOUND", {"service_account_id": str(missing)}
    )

  async def test_revoking_one_key_leaves_the_account_and_is_idempotent(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    caller = caller_for(seeded.user_id)
    account_id = await insert_account(session, seeded.company_id, seeded.user_id)
    minted = ok(await mint_service_account_key(session, seeded.company_id, caller, account_id, MintKeyInput(scopes=["invoices:read"])))
    key_id = UUID(minted.key.id)

    view = ok(await revoke_service_account_key(session, seeded.company_id, caller, account_id, key_id))
    assert view.revoked_at is not None
    assert ok(await revoke_service_account_key(session, seeded.company_id, caller, account_id, key_id)).revoked_at == view.revoked_at
    detail = await get_service_account(session, seeded.company_id, account_id)
    assert detail is not None
    assert (detail.status, [k.id for k in detail.keys]) == ("active", [minted.key.id])

    missing = uuid4()
    assert await revoke_service_account_key(session, seeded.company_id, caller, account_id, missing) == ServiceAccountFailure(
      "SERVICE_ACCOUNT_KEY_NOT_FOUND", {"service_account_id": str(account_id), "key_id": str(missing)}
    )

  async def test_only_an_owner_or_admin_revokes(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    account_id = await insert_account(session, seeded.company_id, seeded.user_id)
    member = await insert_user(session)
    await insert_company_member(session, seeded.company_id, member, "member")
    assert await revoke_service_account(session, seeded.company_id, caller_for(member), account_id) == ServiceAccountFailure("SERVICE_ACCOUNT_ADMIN_REQUIRED")


@pytest.mark.asyncio
class TestOverview:
  async def test_summarizes_each_account_with_its_sponsors_name_and_key_counts(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await session.execute(
      text("INSERT INTO profiles (id, email, full_name) VALUES (:u, 'a@b.se', '  ') ON CONFLICT (id) DO UPDATE SET email = 'a@b.se', full_name = '  '"),
      {"u": seeded.user_id},
    )
    caller = caller_for(seeded.user_id)
    account_id = await insert_account(session, seeded.company_id, seeded.user_id)
    keys = [ok(await mint_service_account_key(session, seeded.company_id, caller, account_id, MintKeyInput(scopes=["invoices:read"]))) for _ in range(2)]
    ok(await revoke_service_account_key(session, seeded.company_id, caller, account_id, UUID(keys[0].key.id)))

    [summary] = await summarize_service_accounts(session, seeded.company_id)
    assert (summary.sponsor_name, summary.live_key_count, summary.revoked_key_count) == ("a@b.se", 1, 1)


class TestV1Schemas:
  def test_is_uuid(self) -> None:
    assert is_uuid("5B6C1D2E-0000-4000-8000-0000000000A1")
    assert not is_uuid("not-a-uuid")
    assert not is_uuid("5b6c1d2e-0000-4000-8000-0000000000a1\n")

  def test_create_body_refuses_a_blank_name(self) -> None:
    assert safe_parse(CreateServiceAccountBody, {"name": "Synk"}).success
    assert not safe_parse(CreateServiceAccountBody, {"name": "   "}).success
    assert not safe_parse(CreateServiceAccountBody, {"name": "x" * 101}).success

  def test_mint_body_never_grants_the_manage_scope(self) -> None:
    assert safe_parse(MintServiceAccountKeyBody, {"scopes": ["invoices:read"]}).success
    assert not safe_parse(MintServiceAccountKeyBody, {"scopes": ["service_accounts:manage"]}).success
    assert not safe_parse(MintServiceAccountKeyBody, {"scopes": []}).success
    refused = safe_parse(MintServiceAccountKeyBody, {"scopes": ["invoices:read", "service_accounts:manage"]})
    assert refused.error is not None
    [issue] = refused.error.issues
    assert (issue.code, issue.path) == ("invalid_value", ["scopes", 1])
    assert issue.message.startswith('Invalid option: expected one of "')
