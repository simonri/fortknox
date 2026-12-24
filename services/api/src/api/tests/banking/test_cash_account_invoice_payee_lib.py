"""Port of src/lib/cash-accounts/__tests__/invoice-payee.test.ts (18 cases): the payee view of a cash account
(api.cash_accounts.invoice_payee, ported early by banking.api.01). blankPrimaryPayeeAccount's 3 cases are on its web copy
(apps/web/src/lib/cash-accounts/invoice-payee-rules.test.ts): only the payment settings page calls it.

The pure cases are as in the TS. The write cases ran on a queued Supabase mock and asserted the update/insert/upsert
payloads; here they run on real rows and assert what the call wrote (and what it left alone). The TS mocked
syncMappedAccounts (import_export) and findFreeLedgerAccount; the first is import_export's stub, faked with its TS
behavior (the conftest's owner fakes), the second runs for real over the company's rows. The invoicing payment-account
normalizer is invoicing's stub, faked the same way.
"""

from typing import Any
from uuid import UUID

import pytest
from api.cash_accounts.invoice_payee import (
  cash_account_payee,
  insert_manual_bank_account,
  is_bank_cash_account,
  is_usable_invoice_payee,
  plan_manual_bank_account,
  propagate_legacy_payee_write,
  set_typed_account_identity,
  update_cash_account_payee,
)
from api.models.user import User
from api.tests.banking.cash_world import hidden
from api.tests.banking.conftest import cash_account, insert_bank_connection, insert_cash_account
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession


def account(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "ca-1",
    "company_id": "company-1",
    "bank_connection_id": None,
    "external_uid": None,
    "iban": None,
    "bban": None,
    "payee_iban": None,
    "bank_name": None,
    "clearing_number": None,
    "account_number": None,
    "bankgiro": None,
    "plusgiro": None,
    "swish": None,
    "bic": None,
    "bank_code": None,
    "foreign_account_number": None,
    "invoice_payee": True,
    "name": "Företagskonto",
    "currency": "SEK",
    "ledger_account": "1930",
    "enabled": True,
    "is_primary": True,
    "source": "manual",
    **overrides,
  }


class TestCashAccountPayee:
  def test_normalises_iban_and_bic_and_passes_the_giro_numbers_through(self) -> None:
    payee = cash_account_payee(account(payee_iban="se45 5000 0000 0583 9825 7466", bic="esse sess", bankgiro="5050-1234"))
    assert payee["iban"] == "SE4550000000058398257466"
    assert payee["bic"] == "ESSESESS"
    assert payee["bankgiro"] == "5050-1234"
    assert payee["plusgiro"] is None


class TestIsUsableInvoicePayee:
  def test_needs_the_payee_flag_enabled_and_identifiers_the_currency_accepts(self) -> None:
    assert is_usable_invoice_payee(account(bankgiro="5050-1234"), "SEK") is True
    assert is_usable_invoice_payee(account(bankgiro="5050-1234", invoice_payee=False), "SEK") is False
    assert is_usable_invoice_payee(account(bankgiro="5050-1234", enabled=False), "SEK") is False
    assert is_usable_invoice_payee(account(), "SEK") is False

  def test_a_sek_account_with_an_iban_is_a_usable_eur_payee_a_bankgiro_only_one_is_not(self) -> None:
    assert is_usable_invoice_payee(account(payee_iban="SE4550000000058398257466"), "EUR") is True
    # The bank-identity iban never prints: only payee_iban counts.
    assert is_usable_invoice_payee(account(iban="SE4550000000058398257466"), "EUR") is False
    assert is_usable_invoice_payee(account(bankgiro="5050-1234"), "EUR") is False

  def test_accepts_the_usd_routing_triple_without_an_iban(self) -> None:
    assert (
      is_usable_invoice_payee(account(currency="USD", ledger_account="1933", bank_code="021000021", foreign_account_number="12345678", bic="CHASUS33"), "USD")
      is True
    )


class TestIsBankCashAccount:
  def test_keeps_giro_bank_rows_and_drops_psp_clearing_accounts_and_the_cash_till(self) -> None:
    for ledger, expected in (("1920", True), ("1930", True), ("1945", True), ("1910", False), ("1919", False), ("1686", False), ("1584", False)):
      assert is_bank_cash_account({"ledger_account": ledger}) is expected


@pytest.mark.asyncio
class TestUpdateCashAccountPayee:
  async def test_writes_only_the_supplied_keys_clears_with_null_normalises_iban_bic(self, session: AsyncSession, company: UUID) -> None:
    cash_id = await insert_cash_account(session, company, plusgiro="123456-7", swish="1231234567", iban="SE9912000000000000000001")
    other_company_row = await insert_cash_account(session, company, ledger_account="1931", bankgiro="9999-9999")
    await update_cash_account_payee(
      session, company, cash_id, {"bankgiro": "5050-1234", "plusgiro": None, "iban": "se45 5000 0000 0583 9825 7466", "invoice_payee": True}
    )
    row = await cash_account(session, cash_id)
    assert row is not None
    assert {k: row[k] for k in ("bankgiro", "plusgiro", "payee_iban", "invoice_payee")} == {
      "bankgiro": "5050-1234",
      "plusgiro": None,
      "payee_iban": "SE4550000000058398257466",
      "invoice_payee": True,
    }
    # Untouched keys keep their value (never nulled), and the bank-identity iban is not the payee iban.
    assert row["swish"] == "1231234567"
    assert row["iban"] == "SE9912000000000000000001"
    # Scoped to the company and the id.
    assert (await cash_account(session, other_company_row))["bankgiro"] == "9999-9999"  # type: ignore[index]
    assert await update_cash_account_payee(session, UUID(int=1), cash_id, {"bankgiro": "1111-1111"}) is None
    assert (await cash_account(session, cash_id))["bankgiro"] == "5050-1234"  # type: ignore[index]


@pytest.mark.asyncio
class TestSetTypedAccountIdentity:
  IBAN = "SE4550000000058398257466"

  async def test_writes_only_iban_and_only_on_a_disabled_manual_row_no_bank_connection_holds(self, session: AsyncSession, company: UUID) -> None:
    duplicate = await insert_cash_account(session, company, ledger_account="1931", enabled=False, iban=self.IBAN, payee_iban=self.IBAN)
    before = await cash_account(session, duplicate)
    row = await set_typed_account_identity(session, company, duplicate, None)
    assert row is not None
    assert (row["id"], row["iban"]) == (duplicate, None)
    assert {k for k, v in row.items() if v != before[k]} <= {"iban", "updated_at"}  # type: ignore[index]

  async def test_answers_null_when_the_row_no_longer_qualifies(self, session: AsyncSession, company: UUID, user: User) -> None:
    connection = await insert_bank_connection(session, company, user.id)
    taken_over = await insert_cash_account(session, company, ledger_account="1931", enabled=False, iban=self.IBAN, bank_connection_id=connection)
    turned_on = await insert_cash_account(session, company, ledger_account="1935", iban=self.IBAN)
    synced = await insert_cash_account(session, company, ledger_account="1936", enabled=False, iban=self.IBAN, source="enable_banking")
    for cash_id in (taken_over, turned_on, synced):
      assert await set_typed_account_identity(session, company, cash_id, None) is None
      assert (await cash_account(session, cash_id))["iban"] == self.IBAN  # type: ignore[index]
    assert await set_typed_account_identity(session, UUID(int=1), synced, None) is None

  async def test_throws_on_a_database_error_instead_of_reporting_success(self, session: AsyncSession, company: UUID) -> None:
    duplicate = await insert_cash_account(session, company, ledger_account="1931", enabled=False)
    async with hidden(session, "cash_accounts"):
      with pytest.raises(DBAPIError):
        async with session.begin_nested():
          await set_typed_account_identity(session, company, duplicate, None)


@pytest.mark.asyncio
class TestPlanAndInsertManualBankAccount:
  async def test_allocates_a_free_19xx_slot_past_every_row_syncs_the_chart_and_inserts_a_manual_payee_row(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_cash_account(session, company, ledger_account="1930", is_primary=True)  # the seeded manual 1930
    typed = {"name": "Sparkonto", "currency": "sek", "payee": {"bankgiro": "5050-1234", "iban": " se45 5000 0000 0583 9825 7466 "}}
    planned = await plan_manual_bank_account(session, company, typed)
    assert planned["ok"] is True
    created = await insert_manual_bank_account(session, company, user.id, typed, planned["plan"])
    assert {
      k: created[k] for k in ("company_id", "ledger_account", "currency", "name", "source", "invoice_payee", "is_primary", "bankgiro", "iban", "payee_iban")
    } == {
      "company_id": company,
      "ledger_account": "1931",
      "currency": "SEK",
      "name": "Sparkonto",
      "source": "manual",
      "invoice_payee": True,
      "is_primary": False,
      "bankgiro": "5050-1234",
      "iban": "SE4550000000058398257466",
      "payee_iban": "SE4550000000058398257466",
    }
    # The chart now carries the slot, so bookings and pickers see it.
    chart = (await session.execute(text("SELECT 1 FROM chart_of_accounts WHERE company_id = :c AND account_number = '1931'"), {"c": company})).first()
    assert chart is not None

  async def test_refuses_a_requested_ledger_account_another_row_already_holds(self, session: AsyncSession, company: UUID) -> None:
    await insert_cash_account(session, company, ledger_account="1930")
    await insert_cash_account(session, company, ledger_account="1931")
    planned = await plan_manual_bank_account(session, company, {"currency": "SEK", "ledger_account": "1931"})
    assert planned == {"ok": False, "reason": "ledger_taken", "ledger_account": "1931"}
    count = (await session.execute(text("SELECT count(*) FROM cash_accounts WHERE company_id = :c"), {"c": company})).scalar_one()
    assert count == 2


async def _defaults(session: AsyncSession, company: UUID) -> dict[str, str]:
  rows = await session.execute(text("SELECT currency, cash_account_id FROM invoice_payee_defaults WHERE company_id = :c"), {"c": company})
  return {r.currency: str(r.cash_account_id) for r in rows}


async def _default(session: AsyncSession, company: UUID, currency: str, cash_id: UUID) -> None:
  await session.execute(
    text("INSERT INTO invoice_payee_defaults (company_id, currency, cash_account_id) VALUES (:c, :cur, :id)"), {"c": company, "cur": currency, "id": cash_id}
  )


@pytest.mark.asyncio
class TestPropagateLegacyPayeeWrite:
  async def test_writes_a_legacy_sek_column_change_through_to_the_sek_default_account(self, session: AsyncSession, company: UUID) -> None:
    cash_id = await insert_cash_account(session, company, is_primary=True, swish="1231234567")
    await _default(session, company, "SEK", cash_id)
    written = await propagate_legacy_payee_write(session, company, {"bankgiro": "5050-1234"})
    assert written == ["SEK"]
    row = await cash_account(session, cash_id)
    assert row is not None
    assert (row["invoice_payee"], row["bankgiro"], row["swish"]) == (True, "5050-1234", "1231234567")
    assert await _defaults(session, company) == {"SEK": str(cash_id)}

  async def test_adopts_the_primary_sek_account_when_no_sek_default_exists_yet(self, session: AsyncSession, company: UUID) -> None:
    primary_id = await insert_cash_account(session, company, is_primary=True, bic="OLDBIC")
    written = await propagate_legacy_payee_write(session, company, {"iban": "SE4550000000058398257466", "bic": ""})
    assert written == ["SEK"]
    assert await _defaults(session, company) == {"SEK": str(primary_id)}
    row = await cash_account(session, primary_id)
    assert row is not None
    assert (row["invoice_payee"], row["payee_iban"], row["bic"]) == (True, "SE4550000000058398257466", None)

  async def test_a_full_map_entry_replaces_every_payee_field_currencies_without_a_default_are_skipped(self, session: AsyncSession, company: UUID) -> None:
    cash_id = await insert_cash_account(session, company, bankgiro="5050-1234", swish="1231234567")
    await _default(session, company, "EUR", cash_id)
    written = await propagate_legacy_payee_write(
      session,
      company,
      {"invoice_payment_accounts": {"EUR": {"iban": "SE4550000000058398257466", "bic": "ESSESESS"}, "USD": {"iban": "GB33BUKB20201555555555"}}},
    )
    assert written == ["EUR"]
    row = await cash_account(session, cash_id)
    assert row is not None
    assert {k: row[k] for k in ("invoice_payee", "payee_iban", "bic", "bankgiro", "swish")} == {
      "invoice_payee": True,
      "payee_iban": "SE4550000000058398257466",
      "bic": "ESSESESS",
      "bankgiro": None,
      "swish": None,
    }

  async def test_does_nothing_when_the_change_carries_no_payment_instructions(self, session: AsyncSession, company: UUID) -> None:
    cash_id = await insert_cash_account(session, company, is_primary=True)
    assert await propagate_legacy_payee_write(session, company, {"email": "x@y.se"}) == []
    assert await _defaults(session, company) == {}
    assert (await cash_account(session, cash_id))["invoice_payee"] is False  # type: ignore[index]
