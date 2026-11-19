"""Port of tests/pg/cash-accounts-invoice-payee.pg.test.ts (9): migration 20260904010000, the payee fields on
cash_accounts, invoice_payee_defaults, and the kept SQL triggers that mirror the default account per currency into
company_settings.invoice_payment_accounts plus the legacy SEK columns (mirror_invoice_payee_defaults), audit the
writes, and keep payee columns owner/admin-only (cash_accounts_payee_admin_only).

Accounted wrote on the superuser pool; here the writes run in the test's session with no user in the context (the
trusted path the triggers let through). `withUserContext(member)` is `as_user`, which the kept trigger reads through
app.current_user_id(); each refused statement runs in its own savepoint as the TS's one-transaction-per-expectation.

"RLS: members read the defaults, only owner/admin write them": Fortknox has no RLS (PLAN 4.1 step 4). The read half
runs as an ORM select inside tenancy's company_scope. The write half goes through the one Fortknox door that writes
the table, the set_cash_account_payee_default operation (api.cash_accounts.manage, behind PUT
/cash-accounts/invoice-payee-defaults and the v1/MCP tools), which refuses a member with FORBIDDEN before writing; the
TS matched the policy's "row-level security" text, which has no counterpart (DECISIONS banking.tests.02).

"Bank-sync churn does not touch the settings row" compared company_settings.updated_at. The test is one transaction,
so now() never moves and the timestamp would match even after a rewrite; the case compares the row version (ctid)
instead, which any UPDATE changes.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.cash_accounts import manage
from api.companies.scoping import company_scope
from api.models.invoicing import InvoicePayeeDefault
from api.tests.banking.pg_world import as_user, insert_cash_account, refusal, rows, scalar
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user, set_active_company
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_settings(session: AsyncSession, user_id: UUID, company_id: UUID) -> None:
  await session.execute(text("INSERT INTO public.company_settings (user_id, company_id) VALUES (:u, :c)"), {"u": user_id, "c": company_id})


async def settings_row(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  found = await rows(
    session, "SELECT invoice_payment_accounts, bankgiro, iban, plusgiro, bank_name FROM public.company_settings WHERE company_id = :c", c=company_id
  )
  return found[0]


async def set_default(session: AsyncSession, company_id: UUID, currency: str, cash_account_id: str) -> None:
  await session.execute(
    text("""
      INSERT INTO public.invoice_payee_defaults (company_id, currency, cash_account_id) VALUES (:c, :cur, :ca)
      ON CONFLICT (company_id, currency) DO UPDATE SET cash_account_id = EXCLUDED.cash_account_id
    """),
    {"c": company_id, "cur": currency, "ca": cash_account_id},
  )


async def sql(session: AsyncSession, statement: str, **params: Any) -> None:
  await session.execute(text(statement), params)


async def seed(session: AsyncSession) -> tuple[UUID, UUID]:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_settings(session, user_id, company_id)
  return user_id, company_id


async def seed_owner_and_member(session: AsyncSession) -> tuple[UUID, UUID, UUID]:
  owner_id = await insert_user(session)
  member_id = await insert_user(session)
  company_id = await insert_company(session, owner_id)
  await insert_settings(session, owner_id, company_id)
  await insert_company_member(session, company_id, owner_id, "owner")
  await insert_company_member(session, company_id, member_id, "member")
  await set_active_company(session, owner_id, company_id)
  await set_active_company(session, member_id, company_id)
  return owner_id, member_id, company_id


class TestInvoicePayeeAccounts:
  async def test_mirrors_the_default_sek_account_into_the_map_and_the_legacy_columns_and_drops_both_when_the_default_goes(
    self, session: AsyncSession
  ) -> None:
    _, company_id = await seed(session)
    main = await insert_cash_account(session, company_id, "1930", is_primary=True)
    await sql(
      session,
      """UPDATE public.cash_accounts
            SET bankgiro = '5050-1234', bank_name = 'Testbanken', payee_iban = 'SE45 5000 0000 0583 9825 7466', invoice_payee = true
          WHERE id = :id""",
      id=main,
    )
    # No default yet: the settings row is untouched.
    assert (await settings_row(session, company_id))["bankgiro"] is None

    await set_default(session, company_id, "SEK", main)
    row = await settings_row(session, company_id)
    assert row["bankgiro"] == "5050-1234"
    assert row["bank_name"] == "Testbanken"
    assert row["iban"] == "SE4550000000058398257466"
    assert row["invoice_payment_accounts"]["SEK"] == {"bankgiro": "5050-1234", "bank_name": "Testbanken", "iban": "SE4550000000058398257466"}

    # Editing the account's payee fields re-mirrors.
    await sql(session, "UPDATE public.cash_accounts SET plusgiro = '123456-7' WHERE id = :id", id=main)
    row = await settings_row(session, company_id)
    assert row["plusgiro"] == "123456-7"
    assert row["invoice_payment_accounts"]["SEK"]["plusgiro"] == "123456-7"

    # Bank-sync churn on the same row does not touch the settings row (its row version stays the same).
    before = await scalar(session, "SELECT ctid::text FROM public.company_settings WHERE company_id = :c", c=company_id)
    await sql(session, "UPDATE public.cash_accounts SET balance = 1000, name = 'Nytt namn' WHERE id = :id", id=main)
    after = await scalar(session, "SELECT ctid::text FROM public.company_settings WHERE company_id = :c", c=company_id)
    assert after == before

    # A bank-sync write of the bank-identity iban is not a payee change.
    await sql(session, "UPDATE public.cash_accounts SET iban = 'SE9999999999999999999999' WHERE id = :id", id=main)
    assert (await settings_row(session, company_id))["iban"] == "SE4550000000058398257466"

    # Removing the default drops the SEK key and clears the legacy columns: the admin said "nothing to print", so the
    # send gate asks for an account instead of printing a possibly closed one.
    await sql(session, "DELETE FROM public.invoice_payee_defaults WHERE company_id = :c", c=company_id)
    row = await settings_row(session, company_id)
    assert "SEK" not in row["invoice_payment_accounts"]
    assert row["bankgiro"] is None
    assert row["plusgiro"] is None

  async def test_lets_one_account_be_the_default_for_several_currencies_and_leaves_other_currencies_alone(self, session: AsyncSession) -> None:
    _, company_id = await seed(session)
    await sql(
      session,
      """UPDATE public.company_settings SET invoice_payment_accounts = '{"USD": {"iban": "GB33BUKB20201555555555"}}'::jsonb WHERE company_id = :c""",
      c=company_id,
    )
    sek = await insert_cash_account(session, company_id, "1930", is_primary=True, iban="SE4550000000058398257466")
    await sql(
      session, "UPDATE public.cash_accounts SET payee_iban = 'SE4550000000058398257466', bic = 'ESSESESS', invoice_payee = true WHERE id = :id", id=sek
    )
    await set_default(session, company_id, "SEK", sek)
    await set_default(session, company_id, "EUR", sek)

    row = await settings_row(session, company_id)
    assert row["invoice_payment_accounts"]["SEK"] == {"iban": "SE4550000000058398257466", "bic": "ESSESESS"}
    assert row["invoice_payment_accounts"]["EUR"] == {"iban": "SE4550000000058398257466", "bic": "ESSESESS"}
    # USD had no default: the legacy entry survives as fallback.
    assert row["invoice_payment_accounts"]["USD"] == {"iban": "GB33BUKB20201555555555"}

  async def test_rejects_a_second_default_for_the_same_currency_and_an_account_from_another_company(self, session: AsyncSession) -> None:
    user_id, company_id = await seed(session)
    other_company_id = await insert_company(session, user_id, name="Annat AB")
    await insert_settings(session, user_id, other_company_id)
    own = await insert_cash_account(session, company_id, "1930", is_primary=True)
    foreign = await insert_cash_account(session, other_company_id, "1930", is_primary=True)

    await set_default(session, company_id, "SEK", own)
    duplicate = await refusal(
      session,
      session.execute(
        text("INSERT INTO public.invoice_payee_defaults (company_id, currency, cash_account_id) VALUES (:c, 'SEK', :ca)"), {"c": company_id, "ca": own}
      ),
    )
    assert "duplicate key" in duplicate.message
    cross = await refusal(
      session,
      session.execute(
        text("INSERT INTO public.invoice_payee_defaults (company_id, currency, cash_account_id) VALUES (:c, 'EUR', :ca)"), {"c": company_id, "ca": foreign}
      ),
    )
    assert "invoice_payee_defaults_same_company" in cross.message

  async def test_rls_members_read_the_defaults_only_owner_admin_write_them(self, session: AsyncSession) -> None:
    owner_id, member_id, company_id = await seed_owner_and_member(session)
    account = await insert_cash_account(session, company_id, "1930", is_primary=True)

    async with company_scope(session, owner_id, company_id):
      await session.execute(
        text("INSERT INTO public.invoice_payee_defaults (company_id, currency, cash_account_id) VALUES (:c, 'SEK', :ca)"), {"c": company_id, "ca": account}
      )
      seen = (await session.execute(select(func.count()).select_from(InvoicePayeeDefault).where(InvoicePayeeDefault.company_id == company_id))).scalar_one()
      assert seen == 1

    async with company_scope(session, member_id, company_id):
      # A member reads the defaults ...
      seen = (await session.execute(select(func.count()).select_from(InvoicePayeeDefault).where(InvoicePayeeDefault.company_id == company_id))).scalar_one()
      assert seen == 1
      # ... and is refused writing one.
      ctx = manage.CashAccountOperationContext(session, company_id, member_id, structlog.get_logger("test"))
      outcome = await manage.set_cash_account_payee_default(ctx, {"currency": "EUR", "cash_account_id": account})
    assert outcome.ok is False
    assert outcome.code == "FORBIDDEN"
    assert await scalar(session, "SELECT count(*)::int FROM public.invoice_payee_defaults WHERE company_id = :c AND currency = 'EUR'", c=company_id) == 0

  async def test_audits_payee_edits_on_cash_accounts_and_default_changes(self, session: AsyncSession) -> None:
    _, company_id = await seed(session)
    account = await insert_cash_account(session, company_id, "1930", is_primary=True)
    await sql(session, "UPDATE public.cash_accounts SET bankgiro = '5050-1234' WHERE id = :id", id=account)
    await sql(session, "UPDATE public.cash_accounts SET balance = 5 WHERE id = :id", id=account)
    cash_audit = await rows(
      session,
      """SELECT action, new_state->>'bankgiro' AS new_bg FROM public.audit_log
          WHERE table_name = 'cash_accounts' AND record_id = :id ORDER BY created_at, id""",
      id=account,
    )
    assert cash_audit == [{"action": "UPDATE", "new_bg": "5050-1234"}]

    await set_default(session, company_id, "SEK", account)
    default_id = uuid4()
    await sql(
      session,
      "INSERT INTO public.invoice_payee_defaults (id, company_id, currency, cash_account_id) VALUES (:id, :c, 'EUR', :ca)",
      id=default_id,
      c=company_id,
      ca=account,
    )
    default_audit = await rows(
      session, "SELECT action, company_id FROM public.audit_log WHERE table_name = 'invoice_payee_defaults' AND record_id = :id", id=default_id
    )
    assert default_audit == [{"action": "INSERT", "company_id": company_id}]

  async def test_leaves_the_legacy_sek_columns_alone_when_the_map_has_no_sek_entry_legacy_only_companies(self, session: AsyncSession) -> None:
    _, company_id = await seed(session)
    await sql(session, "UPDATE public.company_settings SET bankgiro = '991-2346', invoice_payment_accounts = '{}'::jsonb WHERE company_id = :c", c=company_id)
    eur = await insert_cash_account(session, company_id, "1932", currency="EUR")
    await sql(session, "UPDATE public.cash_accounts SET payee_iban = 'DE89370400440532013000', invoice_payee = true WHERE id = :id", id=eur)
    await set_default(session, company_id, "EUR", eur)
    row = await settings_row(session, company_id)
    assert row["invoice_payment_accounts"]["EUR"] == {"iban": "DE89370400440532013000"}
    assert row["bankgiro"] == "991-2346"

  async def test_refuses_invoice_payee_on_anything_but_a_giro_bank_ledger_bas_1920_1999_whoever_writes_it(self, session: AsyncSession) -> None:
    _, company_id = await seed(session)
    for ledger in ("1686", "1910"):
      refused = await refusal(
        session,
        session.execute(
          text(
            "INSERT INTO public.cash_accounts (company_id, ledger_account, currency, bankgiro, invoice_payee) VALUES (:c, :l, 'SEK', '5050-1234', true)"
          ),
          {"c": company_id, "l": ledger},
        ),
      )
      assert "INVOICE_PAYEE_ACCOUNT_INVALID" in refused.message
    till = await insert_cash_account(session, company_id, "1910")
    await refusal(session, session.execute(text("UPDATE public.cash_accounts SET invoice_payee = true WHERE id = :id"), {"id": till}))
    bank = await insert_cash_account(session, company_id, "1920")
    await sql(session, "UPDATE public.cash_accounts SET bankgiro = '5050-1234', invoice_payee = true WHERE id = :id", id=bank)

  async def test_revoking_an_account_as_payee_drops_its_defaults_disabling_it_member_level_does_not(self, session: AsyncSession) -> None:
    _, company_id = await seed(session)
    main = await insert_cash_account(session, company_id, "1930", is_primary=True)
    await sql(session, "UPDATE public.cash_accounts SET bankgiro = '5050-1234', invoice_payee = true WHERE id = :id", id=main)
    await set_default(session, company_id, "SEK", main)
    await set_default(session, company_id, "EUR", main)

    # "Synkas ej" in the bank picker is a member action and must not undo an admin's payee choice: the defaults and
    # the mirrored columns stay.
    await sql(session, "UPDATE public.cash_accounts SET enabled = false WHERE id = :id", id=main)
    assert await scalar(session, "SELECT count(*)::int FROM public.invoice_payee_defaults WHERE company_id = :c", c=company_id) == 2
    assert (await settings_row(session, company_id))["bankgiro"] == "5050-1234"

    await sql(session, "UPDATE public.cash_accounts SET invoice_payee = false WHERE id = :id", id=main)
    assert await scalar(session, "SELECT count(*)::int FROM public.invoice_payee_defaults WHERE company_id = :c", c=company_id) == 0
    assert (await settings_row(session, company_id))["bankgiro"] is None

  async def test_payee_columns_are_owner_admin_only_at_the_database_sync_style_member_writes_to_other_columns_still_pass(
    self, session: AsyncSession
  ) -> None:
    owner_id, member_id, company_id = await seed_owner_and_member(session)
    main = await insert_cash_account(session, company_id, "1930", is_primary=True)

    await as_user(session, member_id, company_id)
    refused = await refusal(session, session.execute(text("UPDATE public.cash_accounts SET bankgiro = '999-9999' WHERE id = :id"), {"id": main}))
    assert "INVOICE_PAYEE_ADMIN_ONLY" in refused.message

    # Balance, the enabled flag and the bank-identity iban are what sync and the bank picker write: allowed for a member.
    await sql(session, "UPDATE public.cash_accounts SET balance = 10, enabled = false, iban = 'SE4550000000058398257466' WHERE id = :id", id=main)
    assert await rows(session, "SELECT balance::int AS balance, enabled FROM public.cash_accounts WHERE id = :id", id=main) == [
      {"balance": 10, "enabled": False}
    ]

    refused = await refusal(
      session,
      session.execute(
        text("INSERT INTO public.cash_accounts (company_id, ledger_account, currency, bankgiro, invoice_payee) VALUES (:c, '1931', 'SEK', '999-9999', true)"),
        {"c": company_id},
      ),
    )
    assert "INVOICE_PAYEE_ADMIN_ONLY" in refused.message

    await as_user(session, owner_id, company_id)
    await sql(session, "UPDATE public.cash_accounts SET bankgiro = '5050-1234', invoice_payee = true WHERE id = :id", id=main)
    assert await scalar(session, "SELECT bankgiro FROM public.cash_accounts WHERE id = :id", id=main) == "5050-1234"
