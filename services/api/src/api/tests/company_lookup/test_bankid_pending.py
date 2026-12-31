"""Pending BankID identities (port of src/extensions/general/tic/__tests__/bankid-pending.test.ts), over the real table and an in-memory
identity provider. The Google identity, the password and the reset at the provider are has_foreign_credential's own cases too."""

from typing import Any

import pytest
from api.auth.identity import Identity, IdentityError, IdentityUser
from api.company_lookup.tic.bankid_pending import has_foreign_credential, is_unadopted_pending_account, revoke_pending_identity
from api.models.user import User
from api.tests.company_lookup.bankid_harness import BankIdHarness

EMAIL = Identity(provider="email", user_id="auth0|1", email="a@example.com")
GOOGLE = Identity(provider="google", user_id="google-1", email="a@example.com")
SHELL = {"bankid_pending": True, "has_password": False}


def account(identities: list[Identity], app_metadata: dict[str, Any], *, email_verified: bool = False) -> IdentityUser:
  return IdentityUser(sub="auth0|1", email="a@example.com", email_verified=email_verified, app_metadata=app_metadata, identities=identities)


class TestHasForeignCredential:
  @pytest.mark.parametrize(
    ("identities", "app_metadata", "foreign"),
    [
      ([EMAIL], SHELL, False),
      ([], {}, False),
      ([EMAIL, GOOGLE], {"bankid_pending": True}, True),
      ([EMAIL], {"bankid_pending": True, "has_password": True}, True),
    ],
  )
  def test_a_google_identity_or_a_password_of_their_own(self, identities: list[Identity], app_metadata: dict[str, Any], foreign: bool) -> None:
    assert has_foreign_credential(account(identities, app_metadata)) is foreign


class TestIsUnadoptedPendingAccount:
  def test_only_while_unverified_and_without_a_foreign_credential(self) -> None:
    assert is_unadopted_pending_account(account([EMAIL], SHELL)) is True
    # A verified account may have data: the old flow verified addresses it never proved.
    assert is_unadopted_pending_account(account([EMAIL], {"bankid_linked": True}, email_verified=True)) is False
    assert is_unadopted_pending_account(account([EMAIL], {"has_password": True})) is False


async def revoke(bankid: BankIdHarness, user: User, prior: dict[str, Any] | None) -> bool:
  return await revoke_pending_identity(bankid.session, user.id, user.auth0_sub, prior)


@pytest.mark.asyncio
class TestRevokePendingIdentity:
  async def test_deletes_the_row_and_drops_the_flag_keeping_the_rest(self, bankid: BankIdHarness) -> None:
    user = await bankid.pending_shell()
    other = await bankid.pending_shell("other@example.com", personal_number="198201022343")
    assert await revoke(bankid, user, {"bankid_pending": True, "has_password": True, "provider": "email"}) is True
    assert [row["user_id"] for row in await bankid.identities()] == [other.id]
    # Never bankid_linked, the MFA exemption, on the way out.
    assert bankid.provider_calls("update_user") == [
      (user.auth0_sub, {"app_metadata": {"bankid_pending": None, "has_password": True, "provider": "email"}})
    ]

  async def test_leaves_a_verified_identity_alone(self, bankid: BankIdHarness) -> None:
    user = await bankid.account()
    assert await revoke(bankid, user, None) is True
    assert len(await bankid.identities()) == 1

  async def test_a_failed_delete_leaves_the_metadata_alone(self, bankid: BankIdHarness) -> None:
    user = await bankid.pending_shell()
    await bankid.refuse("DELETE", "bankid_identities")
    assert await revoke(bankid, user, {"bankid_pending": True}) is False
    assert bankid.provider_calls("update_user") == []

  async def test_tolerates_missing_metadata_and_a_provider_that_refuses(self, bankid: BankIdHarness) -> None:
    user = await bankid.pending_shell()
    bankid.idp.fail["update_user"] = IdentityError("boom", code="x")
    assert await revoke(bankid, user, None) is True
    assert bankid.provider_calls("update_user") == [(user.auth0_sub, {"app_metadata": {"bankid_pending": None}})]
    assert await bankid.identities() == []
