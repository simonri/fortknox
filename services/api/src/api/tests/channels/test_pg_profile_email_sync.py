"""Port of tests/pg/profile-email-sync.pg.test.ts: profiles.email follows the account's login address (migration
20260828191950). Accounted's sync_profile_email was a trigger on auth.users; here the writers of users.email call
api.mail.service.sync_profile_email. These cases go through the login sync (an address changed at Auth0); the self-service
change is test_auth_callback.py TestEmailChangeStatus.
"""

from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.tests.fixtures.pg import scalar
from api.users.service import user_service
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Account:
  def __init__(self, session: AsyncSession) -> None:
    self.session, self.sub = session, f"auth0|{uuid4()}"

  async def login(self, email: str, *, verified: bool | None = None) -> UUID:
    return (await user_service.get_or_create_by_sub(self.session, self.sub, email, email_verified=verified)).id

  async def set_profile_email(self, user_id: UUID, email: str) -> None:
    await self.session.execute(text("UPDATE profiles SET email = :e WHERE id = :u"), {"e": email, "u": user_id})

  async def profile_email(self, user_id: UUID) -> str | None:
    return await scalar(self.session, "SELECT email FROM profiles WHERE id = :u", u=user_id)


@pytest_asyncio.fixture
async def account(session: AsyncSession) -> Account:
  return Account(session)


class TestSyncProfileEmail:
  async def test_mirrors_a_login_address_change_into_profiles_email(self, account: Account) -> None:
    user_id = await account.login("before@test.invalid")
    assert await account.profile_email(user_id) == "before@test.invalid"
    await account.login("changed@test.invalid")
    assert await account.profile_email(user_id) == "changed@test.invalid"

  async def test_does_not_clobber_profiles_on_unrelated_account_updates(self, account: Account) -> None:
    user_id = await account.login("login@test.invalid", verified=False)
    await account.set_profile_email(user_id, "manual@test.invalid")
    await account.login("login@test.invalid", verified=True)
    assert await scalar(account.session, "SELECT email_verified FROM users WHERE id = :u", u=user_id) is True
    assert await account.profile_email(user_id) == "manual@test.invalid"

  async def test_syncs_even_when_profiles_email_was_already_divergent(self, account: Account) -> None:
    user_id = await account.login("login@test.invalid")
    await account.set_profile_email(user_id, "stale@test.invalid")
    await account.login("fresh@test.invalid")
    assert await account.profile_email(user_id) == "fresh@test.invalid"
