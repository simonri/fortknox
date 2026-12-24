"""Port of tests/pg/cash-accounts-payee-iban-follows-identity.pg.test.ts (7 of 8 cases), against the kept trigger
cash_accounts_payee_iban_follows_identity (20261027001000, crm#1483): a printed IBAN (payee_iban) that was a copy of its
account's bank IBAN (iban) follows the account when the identity is rewritten; a typed one, a cleared identity, an
explicit payee write and a member's write leave it alone.

Dropped: the repair of stale copies at the end of the migration, a one-time cleanup of rows written before the trigger;
Fortknox starts fresh (PLAN 1) and has the trigger from its first schema, so it neither holds such rows nor has the SQL.
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.cash_accounts.psd2 import promote_psd2_cash_account
from api.tests.banking.pg_world import insert_cash_account, rows
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_user, seed_company, set_active_company, step
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SAVINGS = "SE4550000000058398257466"
SAVINGS_SPACED = "SE45 5000 0000 0583 9825 7466"
TRANSACTION = "SE3550000000054910000003"
TYPED = "SE7280000810340009783242"


@dataclass(frozen=True, slots=True)
class World:
  session: AsyncSession
  owner: Seeded
  account: str

  async def update(self, **columns: str | None) -> None:
    assignments = ", ".join(f"{column} = :{column}" for column in columns)
    await step(self.session, text(f"UPDATE cash_accounts SET {assignments} WHERE id = :id"), {"id": self.account, **columns})

  async def print_payee(self, payee_iban: str | None) -> None:
    await step(self.session, text("UPDATE cash_accounts SET payee_iban = :p, invoice_payee = true WHERE id = :id"), {"id": self.account, "p": payee_iban})

  async def ibans(self) -> tuple[str | None, str | None]:
    (found,) = await rows(self.session, "SELECT iban, payee_iban FROM cash_accounts WHERE id = :id", id=self.account)
    return found["iban"], found["payee_iban"]

  async def set_sek_default(self) -> None:
    await self.session.execute(
      text("INSERT INTO invoice_payee_defaults (company_id, currency, cash_account_id) VALUES (:c, 'SEK', :id)"),
      {"c": self.owner.company_id, "id": self.account},
    )

  async def settings_iban(self) -> dict[str, Any]:
    (found,) = await rows(
      self.session,
      "SELECT iban, invoice_payment_accounts->'SEK'->>'iban' AS sek_iban FROM company_settings WHERE company_id = :c",
      c=self.owner.company_id,
    )
    return found


async def company_with_account(session: AsyncSession, iban: str | None) -> World:
  owner = await seed_company(session)
  await session.execute(text("INSERT INTO company_settings (user_id, company_id) VALUES (:u, :c)"), {"u": owner.user_id, "c": owner.company_id})
  return World(session, owner, await insert_cash_account(session, owner.company_id, "1930", is_primary=True, iban=iban))


@pytest_asyncio.fixture
async def copy(session: AsyncSession) -> World:
  """A company with an account that prints a copy of its own bank IBAN."""
  world = await company_with_account(session, SAVINGS_SPACED)
  await world.print_payee(SAVINGS)
  return world


class TestAPrintedIbanThatCopiesTheBankIbanFollowsIt:
  async def test_follows_a_rebind_of_the_identity_in_the_stored_form_and_leaves_a_reformatted_identity_alone(self, copy: World) -> None:
    # The same account in another format is not a new identity.
    await copy.update(iban=SAVINGS)
    assert await copy.ibans() == (SAVINGS, SAVINGS)

    await copy.update(iban="se35 5000 0000 0549 1000 0003")
    assert (await copy.ibans())[1] == TRANSACTION

  async def test_never_touches_a_printed_iban_that_is_not_a_copy(self, copy: World) -> None:
    await copy.print_payee(TYPED)
    await copy.update(iban=TRANSACTION)
    assert await copy.ibans() == (TRANSACTION, TYPED)

  async def test_keeps_the_printed_iban_when_the_identity_is_cleared_and_a_later_identity_does_not_take_it_along(self, copy: World) -> None:
    await copy.update(iban=None)
    assert await copy.ibans() == (None, SAVINGS)
    await copy.update(iban=TRANSACTION)
    assert await copy.ibans() == (TRANSACTION, SAVINGS)

  async def test_lets_a_payee_iban_written_in_the_same_statement_win(self, copy: World) -> None:
    await copy.update(iban=TRANSACTION, payee_iban=TYPED)
    assert await copy.ibans() == (TRANSACTION, TYPED)
    await copy.update(iban=SAVINGS, payee_iban=None)
    assert await copy.ibans() == (SAVINGS, None)

  async def test_re_mirrors_company_settings_for_the_sek_default_and_audits_the_carried_value(self, copy: World) -> None:
    await copy.set_sek_default()
    assert await copy.settings_iban() == {"iban": SAVINGS, "sek_iban": SAVINGS}

    await copy.update(iban=TRANSACTION)
    assert await copy.settings_iban() == {"iban": TRANSACTION, "sek_iban": TRANSACTION}

    audit = await rows(
      copy.session,
      """SELECT old_state->>'payee_iban' AS old_payee, new_state->>'payee_iban' AS new_payee, new_state->>'iban' AS new_iban
           FROM audit_log WHERE table_name = 'cash_accounts' AND record_id = :id
          ORDER BY created_at DESC, xmin::text::bigint DESC LIMIT 1""",
      id=copy.account,
    )
    assert audit == [{"old_payee": SAVINGS, "new_payee": TRANSACTION, "new_iban": TRANSACTION}]

  async def test_carries_the_copy_for_an_owner_but_a_member_writing_the_identity_leaves_what_invoices_print(self, copy: World) -> None:
    session, company_id = copy.session, copy.owner.company_id
    member = await insert_user(session)
    await insert_company_member(session, company_id, member, "member")
    await set_active_company(session, copy.owner.user_id, company_id)
    await set_active_company(session, member, company_id)

    async def printed_after_rebind_by(user_id: UUID) -> tuple[str | None, str | None]:
      writer = await session.begin_nested()
      async with as_user(session, user_id, company_id):
        await copy.update(iban=TRANSACTION)
        seen = await copy.ibans()
      await writer.rollback()
      return seen

    assert await printed_after_rebind_by(member) == (TRANSACTION, SAVINGS)
    assert await printed_after_rebind_by(copy.owner.user_id) == (TRANSACTION, TRANSACTION)

  async def test_keeper_adoption_through_promote_psd2_cash_account_fills_the_identity_and_keeps_a_typed_printed_iban(self, session: AsyncSession) -> None:
    """The RPC never carries a copy: it adopts a ledger holder only when the holder has no IBAN or the same one, and
    moves an account's own row only while that row carries no payee details. Filling in an empty identity on adoption
    must leave the printed IBAN as it is."""
    keeper = await company_with_account(session, None)
    company_id, connection_id = keeper.owner.company_id, uuid4()
    await session.execute(
      text("""INSERT INTO bank_connections (id, company_id, user_id, session_id, status, accounts_data)
              VALUES (:id, :c, :u, 'pg-iban-carry-session', 'active', :accounts)""").bindparams(bindparam("accounts", type_=JSONB)),
      {
        "id": connection_id,
        "c": company_id,
        "u": keeper.owner.user_id,
        "accounts": [{"uid": "pg-iban-carry-uid", "currency": "SEK", "iban": TRANSACTION, "ledger_account": "1930"}],
      },
    )
    await keeper.print_payee(TYPED)
    await keeper.set_sek_default()

    result = await promote_psd2_cash_account(
      session,
      company_id,
      {
        "bank_connection_id": str(connection_id),
        "external_uid": "pg-iban-carry-uid",
        "currency": "SEK",
        "ledger_account": "1930",
        "iban": TRANSACTION,
        "reuse_cash_account_id": keeper.account,
        "expected_session_id": "pg-iban-carry-session",
      },
      [],
    )

    assert str(result["cashAccountId"]) == keeper.account
    assert await rows(session, "SELECT ledger_account, iban, payee_iban FROM cash_accounts WHERE id = :id", id=keeper.account) == [
      {"ledger_account": "1930", "iban": TRANSACTION, "payee_iban": TYPED}
    ]
    assert await keeper.settings_iban() == {"iban": TYPED, "sek_iban": TYPED}
