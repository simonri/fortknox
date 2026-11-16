"""Accounted's src/lib/auth/__tests__/unlink-old-address-identities.pg.test.ts against
api.auth.email_change.unlink_old_address_identities.

The TS fired the trigger on GoTrue's auth.users and read auth.identities and auth.audit_log_entries. The account
lives in Auth0 here, so the identities are the identity provider's (the in-memory provider), the users row is
Fortknox's, and the audit entry is the auth audit log line. GoTrue's ConfirmEmailChange (the user confirmed the
pending address) is `confirmed=True`; an admin-side change is `confirmed=False`.
"""

from uuid import UUID

import pytest
from api.auth.email_change import unlink_old_address_identities
from api.auth.identity import Identity, InMemoryIdentityProvider
from api.tests.fixtures.pg import insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio


async def auth_user(session: AsyncSession, idp: InMemoryIdentityProvider) -> tuple[UUID, str, str]:
  user_id = await insert_user(session)
  email = f"pg-real-{user_id}@test.invalid"
  sub = f"auth0|{user_id}"
  idp.add_user(sub, email, identities=[])
  idp.users[sub].identities = []
  return user_id, sub, email


def add_identity(idp: InMemoryIdentityProvider, sub: str, provider: str, email: str) -> None:
  idp.users[sub].identities.append(
    Identity(provider=provider, user_id=sub if provider == "email" else f"{provider}-{len(idp.users[sub].identities)}", email=email)
  )


def set_providers(idp: InMemoryIdentityProvider, sub: str, providers: list[str]) -> None:
  idp.users[sub].app_metadata = {"provider": providers[0] if providers else "email", "providers": providers}


async def change_email(session: AsyncSession, user_id: UUID, old: str, new: str, *, confirmed: bool) -> None:
  await session.execute(text("UPDATE users SET email = :e WHERE id = :u"), {"e": new, "u": user_id})
  await unlink_old_address_identities(session, user_id, old, new, confirmed=confirmed)


def identities(idp: InMemoryIdentityProvider, sub: str) -> list[dict[str, str]]:
  rows = [{"provider": i.provider, "email": (i.email or "").lower()} for i in idp.users[sub].identities]
  return sorted(rows, key=lambda r: (r["provider"], r["email"]))


def providers(idp: InMemoryIdentityProvider, sub: str) -> object:
  return idp.users[sub].app_metadata.get("providers")


def unlink_entries(logs: list[dict[str, object]], user_id: UUID) -> list[dict[str, object]]:
  return [e for e in logs if e.get("action") == "identity_unlink" and e.get("actor_id") == str(user_id)]


async def test_removes_the_social_identity_bound_to_the_old_address_and_keeps_the_rest(session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
  user_id, sub, old = await auth_user(session, idp)
  new = f"pg-real-new-{user_id}@test.invalid"
  add_identity(idp, sub, "email", old)
  add_identity(idp, sub, "google", old)
  add_identity(idp, sub, "google", f"other-{user_id}@test.invalid")
  set_providers(idp, sub, ["email", "google"])

  await change_email(session, user_id, old, new, confirmed=True)

  assert identities(idp, sub) == [{"provider": "email", "email": old}, {"provider": "google", "email": f"other-{user_id}@test.invalid"}]
  assert providers(idp, sub) == ["email", "google"]


async def test_drops_the_provider_from_app_metadata_when_its_last_identity_goes(session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
  user_id, sub, old = await auth_user(session, idp)
  add_identity(idp, sub, "email", old)
  add_identity(idp, sub, "google", old)
  set_providers(idp, sub, ["email", "google"])

  await change_email(session, user_id, old, f"pg-real-new-{user_id}@test.invalid", confirmed=True)

  assert identities(idp, sub) == [{"provider": "email", "email": old}]
  assert providers(idp, sub) == ["email"]


async def test_gives_a_google_only_account_a_verified_email_identity_after_a_confirmed_change(session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
  user_id, sub, old = await auth_user(session, idp)
  new = f"pg-real-new-{user_id}@test.invalid"
  add_identity(idp, sub, "google", old.upper())
  set_providers(idp, sub, ["google"])

  await change_email(session, user_id, old, new, confirmed=True)

  assert identities(idp, sub) == [{"provider": "email", "email": new}]
  created = next(i for i in idp.users[sub].identities if i.provider == "email")
  assert created.user_id == sub
  assert (created.email, created.email_verified) == (new, True)
  assert providers(idp, sub) == ["email"]


async def test_creates_the_email_identity_unverified_after_an_admin_side_change(session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
  user_id, sub, old = await auth_user(session, idp)
  new = f"pg-real-new-{user_id}@test.invalid"
  add_identity(idp, sub, "google", old)
  set_providers(idp, sub, ["google"])

  await change_email(session, user_id, old, new, confirmed=False)

  assert identities(idp, sub) == [{"provider": "email", "email": new}]
  created = next(i for i in idp.users[sub].identities if i.provider == "email")
  assert (created.email, created.email_verified) == (new, False)


async def test_does_not_create_a_second_email_identity_when_one_already_exists(session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
  user_id, sub, old = await auth_user(session, idp)
  add_identity(idp, sub, "email", old)
  add_identity(idp, sub, "google", old)

  await change_email(session, user_id, old, f"pg-real-new-{user_id}@test.invalid", confirmed=True)

  assert sum(1 for i in idp.users[sub].identities if i.provider == "email") == 1


async def test_never_touches_the_email_identity_even_though_it_carries_the_old_address(session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
  user_id, sub, old = await auth_user(session, idp)
  add_identity(idp, sub, "email", old)
  set_providers(idp, sub, ["email"])

  with capture_logs() as logs:
    await change_email(session, user_id, old, f"pg-real-new-{user_id}@test.invalid", confirmed=True)

  assert identities(idp, sub) == [{"provider": "email", "email": old}]
  assert providers(idp, sub) == ["email"]
  assert unlink_entries(logs, user_id) == []


async def test_leaves_identities_alone_when_the_update_does_not_change_the_email(session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
  user_id, sub, old = await auth_user(session, idp)
  add_identity(idp, sub, "google", old)
  set_providers(idp, sub, ["google"])

  await change_email(session, user_id, old, old, confirmed=False)

  assert identities(idp, sub) == [{"provider": "google", "email": old}]
  assert providers(idp, sub) == ["google"]


async def test_a_case_only_change_still_unlinks_the_identity_on_that_address(session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
  # Accounted's trigger fired on `new.email IS DISTINCT FROM old.email` (case-sensitive) and matched identities by
  # lower(email): a change that only recases the address unlinks the social identity bound to it.
  user_id, sub, old = await auth_user(session, idp)
  add_identity(idp, sub, "email", old)
  add_identity(idp, sub, "google", old)
  set_providers(idp, sub, ["email", "google"])

  await change_email(session, user_id, old, old.upper(), confirmed=True)

  assert [i["provider"] for i in identities(idp, sub)] == ["email"]
  assert providers(idp, sub) == ["email"]


async def test_does_not_touch_other_users_with_a_social_identity_on_the_same_address(session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
  a, sub_a, _ = await auth_user(session, idp)
  _, sub_b, _ = await auth_user(session, idp)
  shared = f"shared-{a}@test.invalid"
  add_identity(idp, sub_a, "google", shared)
  add_identity(idp, sub_b, "google", shared)
  new = f"pg-real-new-{a}@test.invalid"

  await change_email(session, a, shared, new, confirmed=True)

  assert identities(idp, sub_a) == [{"provider": "email", "email": new}]
  assert identities(idp, sub_b) == [{"provider": "google", "email": shared}]


async def test_writes_an_identity_unlink_entry_to_the_auth_audit_log(session: AsyncSession, idp: InMemoryIdentityProvider) -> None:
  user_id, sub, old = await auth_user(session, idp)
  new = f"pg-real-new-{user_id}@test.invalid"
  add_identity(idp, sub, "email", old)
  add_identity(idp, sub, "google", old)

  with capture_logs() as logs:
    await change_email(session, user_id, old, new, confirmed=True)

  entries = unlink_entries(logs, user_id)
  assert len(entries) == 1
  assert entries[0]["actor_username"] == old
  assert entries[0]["log_type"] == "user"
  assert entries[0]["traits"] == {"reason": "email_change", "providers": ["google"], "old_email": old, "new_email": new, "confirmed": True}
