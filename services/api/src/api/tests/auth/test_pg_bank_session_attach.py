"""api.auth.bank_session_attach, the port of the attach_shared_bank_session RPC (migration
20260922080840_attach_shared_bank_session_atomically), on the real database.

Accounted had no pg test of its own for the RPC (its route test, enable-banking/__tests__/attach-route.test.ts,
belongs to banking and mocks it); these pin the RPC's branches: the actor checks, the reusable-source filter, the
already-connected refusal, the per-IBAN offer rule against the actor's existing claims, the account validation and
and the inserted pending_selection connection.
"""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.auth.bank_session_attach import BankSessionAttachError, attach_shared_bank_session
from api.tests.fixtures.pg import Seeded, as_user, insert_company, insert_company_member, insert_user, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ACCOUNTS = [
  {"uid": "acc-1", "iban": "se45 5000 0000 0583 9825 7466", "currency": "SEK", "ledger_account": "1930", "claimed_by_company_id": "x"},
  {"uid": "acc-2", "iban": "SE7280000810340009783242", "currency": "EUR", "enabled": False},
]


async def source_connection(
  session: AsyncSession,
  owner: Seeded,
  *,
  accounts: Any = ACCOUNTS,
  status: str = "active",
  expires: str = "now() + interval '30 days'",
  session_id: str | None = None,
) -> UUID:
  return (
    await session.execute(
      text(f"""
        INSERT INTO bank_connections (company_id, user_id, provider, bank_name, session_id, status, consent_expires, accounts_data, psu_type)
        VALUES (:c, :u, 'enablebanking', 'SEB', :s, :status, {expires}, CAST(:a AS jsonb), 'personal')
        RETURNING id
      """),
      {"c": owner.company_id, "u": owner.user_id, "s": session_id or str(uuid4()), "status": status, "a": json.dumps(accounts)},
    )
  ).scalar_one()


@pytest_asyncio.fixture
async def owner(session: AsyncSession) -> Seeded:
  return await seed_company(session)


@pytest_asyncio.fixture
async def target(session: AsyncSession, owner: Seeded) -> UUID:
  company = await insert_company(session, owner.user_id, name="Andra AB")
  await insert_company_member(session, company, owner.user_id, "owner")
  return company


async def attach(session: AsyncSession, company: UUID, user: UUID | None, source: UUID) -> Any:
  return await attach_shared_bank_session(session, company, user, source)


async def expect_error(session: AsyncSession, company: UUID, user: UUID | None, source: UUID, message: str, sqlstate: str) -> None:
  with pytest.raises(BankSessionAttachError) as raised:
    await attach(session, company, user, source)
  assert (str(raised.value), raised.value.sqlstate) == (message, sqlstate)


class TestAttach:
  async def test_copies_the_unclaimed_accounts_into_a_pending_selection_connection(self, session: AsyncSession, owner: Seeded, target: UUID) -> None:
    source = await source_connection(session, owner)
    receipt = await attach(session, target, owner.user_id, source)
    assert receipt["account_count"] == 2
    assert receipt["bank_name"] == "SEB"
    assert receipt["consent_expires"] is not None
    row: Any = (
      await session.execute(
        text("SELECT company_id, user_id, status, accounts_data, session_id FROM bank_connections WHERE id = :id"), {"id": receipt["connection_id"]}
      )
    ).one()
    src: Any = (await session.execute(text("SELECT session_id FROM bank_connections WHERE id = :id"), {"id": source})).one()
    assert (row.company_id, row.user_id, row.status, row.session_id) == (target, owner.user_id, "pending_selection", src.session_id)
    # The company-specific keys are stripped and every offered account starts enabled.
    assert row.accounts_data == [
      {"uid": "acc-1", "iban": "se45 5000 0000 0583 9825 7466", "currency": "SEK", "enabled": True},
      {"uid": "acc-2", "iban": "SE7280000810340009783242", "currency": "EUR", "enabled": True},
    ]

  async def test_runs_as_the_signed_in_actor(self, session: AsyncSession, owner: Seeded, target: UUID) -> None:
    source = await source_connection(session, owner)
    async with as_user(session, owner.user_id):
      receipt = await attach(session, target, owner.user_id, source)
    assert receipt["account_count"] == 2

  async def test_offers_one_resource_per_iban_and_skips_accounts_without_one(self, session: AsyncSession, owner: Seeded, target: UUID) -> None:
    source = await source_connection(
      session,
      owner,
      accounts=[
        {"uid": "a", "iban": "SE4550000000058398257466", "currency": "SEK"},
        {"uid": "b", "iban": "SE45 5000 0000 0583 9825 7466", "currency": "EUR"},
        {"uid": "c", "currency": "SEK"},
        {"uid": "d", "iban": "", "currency": "SEK"},
      ],
    )
    assert (await attach(session, target, owner.user_id, source))["account_count"] == 1

  async def test_skips_ibans_the_actors_companies_already_claim(self, session: AsyncSession, owner: Seeded, target: UUID) -> None:
    await session.execute(
      text("""
        INSERT INTO cash_accounts (company_id, ledger_account, currency, iban, is_primary, enabled, source)
        VALUES (:c, '1930', 'SEK', 'SE4550000000058398257466', true, true, 'manual')
      """),
      {"c": target},
    )
    source = await source_connection(session, owner)
    receipt = await attach(session, target, owner.user_id, source)
    assert receipt["account_count"] == 1

  async def test_refuses_when_every_account_is_claimed(self, session: AsyncSession, owner: Seeded, target: UUID) -> None:
    source = await source_connection(session, owner, accounts=[{"uid": "a", "currency": "SEK"}])
    await expect_error(session, target, owner.user_id, source, "BANK_REUSABLE_SESSION_NOT_FOUND", "P0002")

  @pytest.mark.parametrize(
    "accounts",
    [
      [{"iban": "SE4550000000058398257466", "currency": "SEK"}],
      [{"uid": "a", "iban": "SE4550000000058398257466", "currency": "sek"}],
      [{"uid": "a", "iban": "SE4550000000058398257466", "currency": "SEK"}, {"uid": "a", "iban": "SE7280000810340009783242", "currency": "SEK"}],
    ],
  )
  async def test_refuses_an_invalid_source_account(self, session: AsyncSession, owner: Seeded, target: UUID, accounts: Any) -> None:
    source = await source_connection(session, owner, accounts=accounts)
    await expect_error(session, target, owner.user_id, source, "BANK_ATTACH_SOURCE_INVALID", "PT409")

  async def test_refuses_a_source_whose_accounts_are_not_an_array(self, session: AsyncSession, owner: Seeded, target: UUID) -> None:
    source = await source_connection(session, owner, accounts={"uid": "a"})
    await expect_error(session, target, owner.user_id, source, "BANK_ATTACH_SOURCE_INVALID", "PT409")

  @pytest.mark.parametrize("status,expires", [("revoked", "now() + interval '30 days'"), ("active", "now() - interval '1 minute'")])
  async def test_only_reuses_a_live_consent(self, session: AsyncSession, owner: Seeded, target: UUID, status: str, expires: str) -> None:
    source = await source_connection(session, owner, status=status, expires=expires)
    await expect_error(session, target, owner.user_id, source, "BANK_REUSABLE_SESSION_NOT_FOUND", "P0002")

  async def test_does_not_reuse_a_connection_of_the_target_company(self, session: AsyncSession, owner: Seeded) -> None:
    source = await source_connection(session, owner)
    await expect_error(session, owner.company_id, owner.user_id, source, "BANK_REUSABLE_SESSION_NOT_FOUND", "P0002")

  async def test_refuses_when_the_target_already_has_a_live_connection_of_the_provider(self, session: AsyncSession, owner: Seeded, target: UUID) -> None:
    source = await source_connection(session, owner)
    await source_connection(session, Seeded(owner.user_id, target, owner.fiscal_period_id), status="pending_selection")
    await expect_error(session, target, owner.user_id, source, "BANK_ATTACH_ALREADY_CONNECTED", "PT409")

  async def test_refuses_another_signed_in_user_or_no_actor(self, session: AsyncSession, owner: Seeded, target: UUID) -> None:
    source = await source_connection(session, owner)
    stranger = await insert_user(session)
    async with as_user(session, stranger):
      await expect_error(session, target, owner.user_id, source, "BANK_ATTACH_ACTOR_DENIED", "42501")
    await expect_error(session, target, None, source, "BANK_ATTACH_ACTOR_DENIED", "42501")

  @pytest.mark.parametrize("role", ["viewer", None])
  async def test_refuses_an_actor_who_cannot_write_the_target(self, session: AsyncSession, owner: Seeded, role: str | None) -> None:
    company = await insert_company(session, owner.user_id, name="Tredje AB")
    if role:
      await insert_company_member(session, company, owner.user_id, role)
    source = await source_connection(session, owner)
    await expect_error(session, company, owner.user_id, source, "BANK_ATTACH_ACTOR_DENIED", "42501")
