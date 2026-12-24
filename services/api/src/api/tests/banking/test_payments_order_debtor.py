"""Ports of src/lib/payments/orders/__tests__/payment-accounts.test.ts (7) and payee-debtor.test.ts (15): the account a bank payment leaves
from and its bank, the account it goes to, and the signer's personnummer. The list every surface shows and the read every prepare makes decide by the
same rule, so an account the list calls payable also prepares (crm#1314)."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.auth.bankid_signer import normalize_signer_personal_number
from api.models.user import User
from api.tests.banking.conftest import insert_bank_connection, insert_cash_account
from api.transactions.payments.order_debtor import bic_from_swedish_iban, load_debtor, payment_account_context, resolve_debtor
from api.transactions.payments.order_payee import resolve_order_payee
from api.transactions.payments.order_payment_accounts import read_payment_accounts
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# 971: a Swedish IBAN at a bank outside the clearing and bank-name tables. 966: Svea Bank.
LUNAR_IBAN, SVEA_IBAN = "SE5497100000012345678901", "SE4496600000000012345678"
ACCOUNT = {"iban": "SE35 5000 0000 0549 1000 0003", "currency": "SEK", "name": "Företagskonto", "enabled": True}


def refused(reason: str) -> dict[str, Any]:
  return {"ok": False, "reason": reason}


def snapshot(**fields: Any) -> dict[str, Any]:
  base = {"iban": "SE3550000000054910000003", "bban": None, "bic": "ESSESESS", "name": "Företagskonto", "currency": "SEK"}
  return {"ok": True, "debtor": {**base, "bank_name": None, "affiliated_aspsp_id": None, "psu_type": None, **fields}}


CARD_BG = {"bankgiro": "5050-1055", "plusgiro": None, "bank_account": None}
NO_CARD = {"bankgiro": None, "plusgiro": None, "bank_account": None}
CARD_PAYEE = {"type": "bankgiro", "bankgiro": "50501055"}
STATED_PAYEE = {"type": "bankgiro", "bankgiro": "54020102"}


class TestResolveOrderPayee:
  def paid(self, payee: dict[str, str], source: str, alternative: dict[str, str] | None = None) -> dict[str, Any]:
    return {"ok": True, "payee": payee, "source": source, "alternative": alternative}

  def test_pays_the_card_account_when_the_invoice_states_the_same_one(self) -> None:
    assert resolve_order_payee({"payee_bankgiro": "5050-1055"}, CARD_BG) == self.paid(CARD_PAYEE, "supplier")

  def test_defaults_to_the_card_and_names_the_different_account_the_invoice_states(self) -> None:
    assert resolve_order_payee({"payee_bankgiro": "5402-0102"}, CARD_BG) == self.paid(CARD_PAYEE, "supplier", STATED_PAYEE)

  def test_pays_the_invoice_account_only_when_a_person_chooses_it_naming_the_card_account_as_the_other(self) -> None:
    result = resolve_order_payee({"payee_bankgiro": "5402-0102"}, CARD_BG, use_stated_payee=True)
    assert result == self.paid(STATED_PAYEE, "invoice", CARD_PAYEE)
    # The only account there is needs no choice.
    assert resolve_order_payee({"payee_bankgiro": "5402-0102"}, NO_CARD) == self.paid(STATED_PAYEE, "invoice")

  def test_uses_the_card_alone_when_the_invoice_states_nothing(self) -> None:
    assert resolve_order_payee({}, CARD_BG) == self.paid(CARD_PAYEE, "supplier")

  def test_refuses_when_neither_source_resolves_naming_what_can_be_fixed(self) -> None:
    assert resolve_order_payee({}, NO_CARD) == refused("payee_missing")
    assert resolve_order_payee({"payee_bankgiro": "1234-5678"}, NO_CARD) == refused("payee_invalid")
    assert resolve_order_payee({}, {**NO_CARD, "bankgiro": "1234-5678"}) == refused("payee_invalid")


class TestNormalizeSignerPersonalNumber:
  def test_accepts_10_or_12_digits_with_a_valid_check_digit_and_returns_12(self) -> None:
    assert [normalize_signer_personal_number(n) for n in ("19900101-1239", "900101-1239")] == ["199001011239"] * 2
    assert [normalize_signer_personal_number(n) for n in ("199001011238", "", None)] == [None] * 3


class TestResolveDebtor:
  def bic(self, account: dict[str, Any], connection: dict[str, Any] | None) -> str:
    return resolve_debtor(account, connection)["debtor"]["bic"]

  def test_names_the_bank_from_the_iban_bank_code(self) -> None:
    assert bic_from_swedish_iban("SE3550000000054910000003") == "ESSESESS"
    assert bic_from_swedish_iban("SE7280000810340009783242") == "SWEDSESS"
    assert bic_from_swedish_iban("SE6860000000000123456789") == "HANDSESS"
    assert resolve_debtor(ACCOUNT, None) == snapshot()

  def test_keeps_the_sparbank_behind_a_shared_bic_and_the_account_context_of_the_connection(self) -> None:
    sparbank = {**ACCOUNT, "iban": "SE7280000810340009783242"}
    fields = {"affiliated_aspsp_id": "08999", "psu_type": "personal"}
    expected = {"iban": sparbank["iban"], "bic": "SWEDSESS", "bank_name": "Sparbanken Skåne"}
    assert resolve_debtor(sparbank, {"bank_name": "Sparbanken Skåne", **fields}) == snapshot(**expected, **fields)
    # An Enable Banking connection stores no affiliate: nothing is derived from the name.
    assert resolve_debtor(sparbank, {"bank_name": "Sparbanken Skåne"}) == snapshot(**expected)

  def test_pays_as_private_only_for_a_connection_made_in_the_personal_context(self) -> None:
    assert [payment_account_context(psu) for psu in ("personal", "business", None)] == ["private", "corporate", "corporate"]

  def test_falls_back_to_the_connection_bank_name_for_a_code_outside_the_clearing_table(self) -> None:
    lf = {**ACCOUNT, "iban": "SE5490200000090212345678"}
    assert self.bic(lf, {"bank_name": "Länsförsäkringar Bank"}) == "ELLFSESS"
    # Neither the code nor a bank name identifies the bank: never guess a BIC.
    assert resolve_debtor(lf, None) == refused("bank_unknown")

  def test_pays_from_a_bank_outside_the_tables_by_the_bic_its_open_payments_connection_stores(self) -> None:
    lunar = {**ACCOUNT, "iban": LUNAR_IBAN}
    assert bic_from_swedish_iban(LUNAR_IBAN) is None
    connection = {"bank_name": "Lunar", "bic": "LUNADK2B", "affiliated_aspsp_id": None, "psu_type": "business"}
    assert resolve_debtor(lunar, connection) == snapshot(iban=LUNAR_IBAN, bic="LUNADK2B", bank_name="Lunar", psu_type="business")
    assert resolve_debtor(lunar, {"bank_name": "Lunar", "bic": None}) == refused("bank_unknown")

  def test_takes_the_connections_bic_over_the_tables_guess_and_the_tables_for_none_or_a_malformed_one(self) -> None:
    # 957: outside the clearing table; the name table would guess SWEDSESS from "sparbank".
    outside = {**ACCOUNT, "iban": "SE6295700000012345678901"}
    assert self.bic(outside, {"bank_name": "Sparbanken Test", "bic": "TESTSES1XXX"}) == "TESTSES1XXX"
    assert self.bic(outside, {"bank_name": "Sparbanken Test", "bic": " testses1 "}) == "TESTSES1"
    assert self.bic(outside, {"bank_name": "Sparbanken Test", "bic": "NOT A BIC"}) == "SWEDSESS"
    assert self.bic(ACCOUNT, {"bank_name": "SEB", "bic": "ESSESESS"}) == "ESSESESS"
    assert self.bic(ACCOUNT, {"bank_name": "SEB", "bic": "TESTSES1"}) == "TESTSES1"

  def test_refuses_an_account_at_a_bank_the_provider_does_not_pay_from_by_its_connections_bic(self) -> None:
    svea = {**ACCOUNT, "iban": SVEA_IBAN}
    for bic in ("SVEASESS", "SVEASESSXXX", "SVEASES1"):
      assert resolve_debtor(svea, {"bank_name": "Svea Bank", "bic": bic}) == refused("bank_not_supported")
    # A disabled account keeps the reason a person can act on.
    assert resolve_debtor({**svea, "enabled": False}, {"bank_name": "Svea Bank", "bic": "SVEASESS"}) == refused("account_disabled")

  def test_refuses_a_svea_bank_account_by_its_iban_when_the_connection_stores_no_bic(self) -> None:
    svea = {**ACCOUNT, "iban": SVEA_IBAN}
    assert resolve_debtor(svea, {"bank_name": "Svea Bank", "bic": None}) == refused("bank_not_supported")
    assert resolve_debtor(svea, None) == refused("bank_not_supported")
    assert resolve_debtor({**ACCOUNT, "iban": LUNAR_IBAN}, {"bank_name": "Lunar", "bic": None}) == refused("bank_unknown")

  def test_refuses_a_disabled_account_another_currency_and_a_missing_or_invalid_iban(self) -> None:
    assert resolve_debtor({**ACCOUNT, "enabled": False}, None) == refused("account_disabled")
    assert resolve_debtor({**ACCOUNT, "currency": "EUR"}, None) == refused("not_sek")
    assert resolve_debtor({**ACCOUNT, "iban": None}, None) == refused("iban_missing")
    assert resolve_debtor({**ACCOUNT, "iban": "SE3550000000054910000004"}, None) == refused("iban_missing")


@pytest.mark.asyncio
class TestTheAccountsAsRows:
  async def account(self, session: AsyncSession, company: UUID, user: User, ledger: str, bank: str, bic: str | None, iban: str, **columns: Any) -> UUID:
    connection = await insert_bank_connection(session, company, user.id, bank_name=bank, bic=bic)
    if bic:
      await session.execute(text("UPDATE bank_connections SET psu_type = 'business' WHERE id = :id"), {"id": connection})
    return await insert_cash_account(session, company, ledger_account=ledger, name=ledger, iban=iban, bank_connection_id=connection, **columns)

  async def test_lists_an_account_payable_by_its_connections_bic_and_one_that_stores_none_as_bank_unknown(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    second = await self.account(session, company, user, "1931", "Lunar", None, "SE5497100000012345678901")
    first = await self.account(session, company, user, "1930", "Lunar", "LUNADK2B", LUNAR_IBAN)
    # A company card is no account a payment leaves from.
    await insert_cash_account(session, company, ledger_account="2890", kind="card")
    accounts = await read_payment_accounts(session, company)
    assert [(a["id"], a["payable"], a["reason"]) for a in accounts] == [(str(first), True, None), (str(second), False, "bank_unknown")]
    assert accounts[0] == {
      "id": str(first),
      "name": "1930",
      "ledger_account": "1930",
      "iban": LUNAR_IBAN,
      "bank_name": "Lunar",
      "payable": True,
      "reason": None,
      "account_context": "corporate",
      "is_primary": False,
    }

  async def test_answers_is_primary_on_every_account(self, session: AsyncSession, company: UUID, user: User) -> None:
    await self.account(session, company, user, "1930", "Lunar", "LUNADK2B", LUNAR_IBAN, is_primary=True)
    await self.account(session, company, user, "1931", "SEB", None, "SE3550000000054910000003")
    assert [a["is_primary"] for a in await read_payment_accounts(session, company)] == [True, False]

  async def test_an_account_at_svea_bank_is_listed_not_payable_and_never_prepares(self, session: AsyncSession, company: UUID, user: User) -> None:
    svea = await self.account(session, company, user, "1930", "Svea Bank", "SVEASESS", SVEA_IBAN)
    [account] = await read_payment_accounts(session, company)
    assert (account["bank_name"], account["payable"], account["reason"]) == ("Svea Bank", False, "bank_not_supported")
    assert await load_debtor(session, company, svea) == refused("bank_not_supported")

  async def test_prepares_from_the_account_the_list_calls_payable_with_the_connections_bic(self, session: AsyncSession, company: UUID, user: User) -> None:
    account = await self.account(session, company, user, "1930", "Lunar", "LUNADK2B", LUNAR_IBAN)
    assert await load_debtor(session, company, account) == snapshot(iban=LUNAR_IBAN, bic="LUNADK2B", name="1930", bank_name="Lunar", psu_type="business")

  async def test_refuses_the_same_iban_on_a_connection_that_stores_no_bic(self, session: AsyncSession, company: UUID, user: User) -> None:
    account = await self.account(session, company, user, "1931", "Lunar", None, LUNAR_IBAN)
    assert await load_debtor(session, company, account) == refused("bank_unknown")

  async def test_answers_not_found_for_an_account_the_company_does_not_have(self, session: AsyncSession, company: UUID, user: User) -> None:
    account = await self.account(session, company, user, "1930", "Lunar", "LUNADK2B", LUNAR_IBAN)
    assert await load_debtor(session, uuid4(), account) == refused("not_found")
    assert await load_debtor(session, company, uuid4()) == refused("not_found")
