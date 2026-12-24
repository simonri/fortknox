"""Port of src/lib/cash-accounts/__tests__/file-account.test.ts (23): which cash account a bank file belongs to
(api.cash_accounts.file_account). The read's cases run on real cash_accounts rows."""

import re
from typing import Any
from uuid import UUID

import pytest
from api.cash_accounts.file_account import file_account_label, is_file_account, load_file_account_match, match_file_account
from api.models.user import User
from api.tests.banking.cash_world import hidden, statements
from api.tests.banking.conftest import insert_cash_account
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# Invented numbers throughout. Swedish IBAN = SE + 2 check digits + 3-digit bank code + a 17-digit account part, which ends
# with the BBAN (in production every stored Swedish IBAN ends with its stored BBAN). The matcher never checks the check
# digits, so they are arbitrary here.
# Swedbank 8327-9, account 123 456 789-0: BBAN 83279 1234567890.
SWEDBANK_IBAN = "SE1280000832791234567890"
# Another account at the same Swedbank clearing.
SWEDBANK_OTHER_IBAN = "SE5580000832799876543210"
# Handelsbanken leaves the clearing out of the IBAN: 6789, 123 456 789.
HANDELSBANKEN_IBAN = "SE4160000000000123456789"
WELL_FORMED = re.compile(r"SE\d{22}")


def row(**overrides: Any) -> dict[str, Any]:
  return {
    "ledger_account": "1930",
    "iban": None,
    "bban": None,
    "clearing_number": None,
    "account_number": None,
    "currency": "SEK",
    "enabled": True,
    "is_primary": False,
    "bank_connection_id": None,
    **overrides,
  }


def printed(clearing: str | None, account: str) -> dict[str, Any]:
  return {"iban": None, "clearing": clearing, "account_number": account}


def by_iban(iban: str) -> dict[str, Any]:
  return {"iban": iban, "clearing": None, "account_number": None}


class TestIsFileAccount:
  def test_fixtures_are_well_formed_swedish_ibans(self) -> None:
    assert all(WELL_FORMED.fullmatch(iban) for iban in (SWEDBANK_IBAN, SWEDBANK_OTHER_IBAN, HANDELSBANKEN_IBAN))

  def test_decides_on_the_iban_alone_when_both_sides_carry_one(self) -> None:
    assert is_file_account(by_iban(SWEDBANK_IBAN), row(iban=SWEDBANK_IBAN))
    assert not is_file_account(by_iban(SWEDBANK_IBAN), row(iban=SWEDBANK_OTHER_IBAN))

  def test_compares_ibans_without_spaces_and_case(self) -> None:
    spaced = re.sub(r"(.{4})", r"\1 ", SWEDBANK_IBAN.lower())
    assert is_file_account(by_iban(SWEDBANK_IBAN), row(iban=spaced))

  def test_matches_the_clearing_and_account_columns_of_a_swedbank_export_to_the_bank_feed_iban(self) -> None:
    assert is_file_account(printed("8327-9", "123 456 789-0"), row(iban=SWEDBANK_IBAN))

  def test_accepts_a_swedbank_clearing_printed_without_its_check_digit(self) -> None:
    assert is_file_account(printed("8327", "1234567890"), row(iban=SWEDBANK_IBAN))

  def test_accepts_an_account_number_printed_without_the_zero_padding_the_iban_carries(self) -> None:
    # 83279 + 0012345678 in the IBAN, 12 345 678 on the statement.
    iban = "SE9980000832790012345678"
    assert WELL_FORMED.fullmatch(iban)
    assert is_file_account(printed("8327-9", "12 345 678"), row(iban=iban))

  def test_accepts_an_account_number_printed_with_the_clearing_in_front(self) -> None:
    assert is_file_account(printed("8327-9", "8327-9, 123 456 789-0"), row(iban=SWEDBANK_IBAN))

  def test_never_matches_another_account_at_the_same_clearing(self) -> None:
    assert not is_file_account(printed("8327-9", "123 456 789-0"), row(iban=SWEDBANK_OTHER_IBAN))

  def test_never_matches_the_same_account_number_at_another_clearing(self) -> None:
    elsewhere = "SE1180000810591234567890"
    assert WELL_FORMED.fullmatch(elsewhere)
    assert not is_file_account(printed("8327-9", "123 456 789-0"), row(iban=elsewhere))

  def test_never_matches_when_one_digit_differs(self) -> None:
    assert not is_file_account(printed("8327-9", "123 456 789-1"), row(iban=SWEDBANK_IBAN))

  def test_reads_a_one_string_number_whose_clearing_the_iban_leaves_out_handelsbanken(self) -> None:
    assert is_file_account(printed(None, "6789 123 456 789"), row(iban=HANDELSBANKEN_IBAN))

  def test_matches_the_bban_a_bank_feed_stored_when_the_row_has_no_iban(self) -> None:
    assert is_file_account(by_iban(SWEDBANK_IBAN), row(bban="832791234567890"))
    assert is_file_account(printed("8327-9", "123 456 789-0"), row(bban="832791234567890"))

  def test_matches_the_clearing_and_account_number_typed_in_for_invoices(self) -> None:
    typed = row(clearing_number="8327-9", account_number="123 456 789-0")
    assert is_file_account(printed("8327-9", "1234567890"), typed)
    assert is_file_account(by_iban(SWEDBANK_IBAN), typed)

  def test_never_matches_a_row_that_carries_no_number_at_all_manual_kassa(self) -> None:
    assert not is_file_account(printed("8327-9", "123 456 789-0"), row())

  def test_never_reads_a_foreign_iban_as_a_swedish_number(self) -> None:
    assert not is_file_account(printed(None, "1234567890"), row(iban="LT121000011234567890"))

  def test_needs_at_least_seven_account_digits_before_the_number_alone_counts(self) -> None:
    # 6789 + 123456 could be anyone's padding; it does not stand for an account.
    assert not is_file_account(printed(None, "6789 123 456"), row(iban="SE4160000000000000123456"))


class TestMatchFileAccount:
  IDENTITY = printed("8327-9", "123 456 789-0")

  def test_returns_none_without_an_identity_or_a_matching_row(self) -> None:
    assert match_file_account(None, [row(iban=SWEDBANK_IBAN)]) is None
    assert match_file_account(self.IDENTITY, [row(iban=SWEDBANK_OTHER_IBAN)]) is None

  def test_picks_the_cash_account_that_is_the_file_account_not_the_1930_next_to_it(self) -> None:  # crm#1204
    rows = [
      row(ledger_account="1930", iban=SWEDBANK_OTHER_IBAN, bank_connection_id="conn-1"),
      row(ledger_account="1931", iban=SWEDBANK_IBAN, bank_connection_id="conn-1", is_primary=True),
    ]
    assert match_file_account(self.IDENTITY, rows, "SEK") == {"ledger_account": "1931", "ledger_accounts": ["1931"]}

  def test_prefers_the_bank_fed_enabled_twin_and_still_allows_every_twin(self) -> None:
    rows = [
      row(ledger_account="1930", iban=SWEDBANK_IBAN, enabled=False),
      row(ledger_account="1935", iban=SWEDBANK_IBAN, bank_connection_id="conn-2"),
    ]
    assert match_file_account(self.IDENTITY, rows, "SEK") == {"ledger_account": "1935", "ledger_accounts": ["1935", "1930"]}

  def test_keeps_the_other_currency_pockets_of_a_multi_currency_iban_out(self) -> None:
    iban = "LT121000011234567890"
    rows = [
      row(ledger_account="1940", iban=iban, currency="EUR", bank_connection_id="c"),
      row(ledger_account="1941", iban=iban, currency="USD", bank_connection_id="c"),
    ]
    assert match_file_account(by_iban(iban), rows, "usd") == {"ledger_account": "1941", "ledger_accounts": ["1941"]}
    assert match_file_account(by_iban(iban), rows, "SEK") is None


class TestFileAccountLabel:
  def test_groups_an_iban_by_four_and_prints_a_domestic_number_as_the_file_did(self) -> None:
    assert file_account_label(by_iban(SWEDBANK_IBAN)) == "SE12 8000 0832 7912 3456 7890"
    assert file_account_label(printed("8327-9", "123 456 789-0")) == "8327-9, 123 456 789-0"


@pytest.mark.asyncio
class TestLoadFileAccountMatch:
  async def test_reads_the_company_cash_accounts_and_matches_them(self, session: AsyncSession, company: UUID, user: User) -> None:
    other_company = await make_company(session, user, name="Annat AB", active=False)
    await insert_cash_account(session, company, ledger_account="1931", iban=SWEDBANK_IBAN)
    # Another company's row of the same bank account is never read.
    await insert_cash_account(session, other_company, ledger_account="1932", iban=SWEDBANK_IBAN)
    match = await load_file_account_match(session, company, printed("8327-9", "1234567890"), "SEK")
    assert match == {"ledger_account": "1931", "ledger_accounts": ["1931"]}

  async def test_reads_nothing_without_an_identity_and_raises_on_a_failed_read(self, session: AsyncSession, company: UUID) -> None:
    async with statements(session) as seen:
      assert await load_file_account_match(session, company, None) is None
    assert seen == []
    async with hidden(session, "cash_accounts"):
      with pytest.raises(RuntimeError, match='cash account lookup failed: relation "cash_accounts" does not exist'):
        await load_file_account_match(session, company, printed("8327-9", "1234567890"))
      # The caller's transaction survived the failed read.
      assert (await session.execute(text("SELECT 1"))).scalar_one() == 1
