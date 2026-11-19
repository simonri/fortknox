"""Ports of three small banking lib suites whose subjects were ported early (banking.api.01 / .03):

- src/lib/bank-sync/__tests__/initial-sync-error.test.ts (5 cases): classifyInitialSyncError.
- src/lib/bank-sync/__tests__/mirror-card-account.test.ts (4 cases): isMirrorCardAccount, MIRROR_CARD_ACCOUNT_NAMES.
- src/lib/cash-accounts/__tests__/ledger-slots.test.ts (7 cases): overflowLedgerSlots, bankLedgerName,
  holderAdoptableBy.
"""

from api.cash_accounts.ledger_slots import bank_ledger_name, holder_adoptable_by, overflow_ledger_slots
from api.open_banking.initial_sync_error import INITIAL_SYNC_DEFERRED, INITIAL_SYNC_TIMEOUT, classify_initial_sync_error
from api.open_banking.mirror_card_account import MIRROR_CARD_ACCOUNT_NAMES, is_mirror_card_account


class TestClassifyInitialSyncError:
  def test_reads_the_deferred_code(self) -> None:
    assert classify_initial_sync_error(INITIAL_SYNC_DEFERRED) == "deferred"

  def test_reads_the_timeout_code(self) -> None:
    assert classify_initial_sync_error(INITIAL_SYNC_TIMEOUT) == "timeout"

  def test_treats_any_other_message_as_a_failure_never_as_text_to_show(self) -> None:
    assert (
      classify_initial_sync_error('Bank transaction persistence failed: duplicate key value violates unique constraint "idx_transactions_company_external_id"')
      == "failed"
    )
    assert classify_initial_sync_error("ASPSP_DOWN") == "failed"

  def test_is_null_when_there_is_nothing_to_show(self) -> None:
    assert classify_initial_sync_error(None) is None
    assert classify_initial_sync_error("") is None
    assert classify_initial_sync_error("   ") is None
    assert classify_initial_sync_error(42) is None

  def test_keeps_the_wire_values_the_accounts_route_and_its_tests_assert_on(self) -> None:
    assert INITIAL_SYNC_DEFERRED == "initial_sync_deferred"
    assert INITIAL_SYNC_TIMEOUT == "initial_sync_timeout"


class TestIsMirrorCardAccount:
  def test_flags_the_svea_card_accounts_when_they_carry_no_iban_and_no_bban(self) -> None:
    assert is_mirror_card_account({"name": "BOKIO_Debit_Business"}) is True
    assert is_mirror_card_account({"name": "SVEA_MQ_Debit_B2B"}) is True
    assert is_mirror_card_account({"name": "BOKIO_Debit_Business", "iban": None, "bban": None}) is True
    # Whitespace around a system identifier is noise, not a different name.
    assert is_mirror_card_account({"name": " BOKIO_Debit_Business "}) is True
    # Empty identifier strings count as absent.
    assert is_mirror_card_account({"name": "BOKIO_Debit_Business", "iban": "", "bban": "  "}) is True

  def test_never_flags_an_account_that_has_its_own_iban_or_bban(self) -> None:
    assert is_mirror_card_account({"name": "BOKIO_Debit_Business", "iban": "SE5796600000096603145318"}) is False
    assert is_mirror_card_account({"name": "BOKIO_Debit_Business", "bban": "96603145318"}) is False

  def test_never_flags_an_unknown_account_without_identifiers(self) -> None:
    assert is_mirror_card_account({"name": "Kortkonto"}) is False
    assert is_mirror_card_account({"name": "bokio_debit_business"}) is False
    assert is_mirror_card_account({"name": None}) is False
    assert is_mirror_card_account({}) is False

  def test_keeps_the_known_name_list_explicit(self) -> None:
    assert sorted(MIRROR_CARD_ACCOUNT_NAMES) == ["BOKIO_Debit_Business", "SVEA_MQ_Debit_B2B"]


class TestOverflowLedgerSlots:
  def test_skips_the_currency_defaults_and_the_taken_slots(self) -> None:
    assert overflow_ledger_slots(["1931"])[:3] == ["1935", "1936", "1937"]

  def test_hands_out_numbers_the_chart_does_not_have_before_the_ones_it_names(self) -> None:
    slots = overflow_ledger_slots([], ["1931", "1935"])
    assert slots[:2] == ["1936", "1937"]
    assert slots[-2:] == ["1931", "1935"]

  def test_is_empty_when_every_slot_is_taken(self) -> None:
    assert overflow_ledger_slots([str(1931 + i) for i in range(29)]) == []


class TestBankLedgerName:
  def test_names_a_new_bank_account_after_its_currency(self) -> None:
    assert bank_ledger_name("sek") == "Bankkonto SEK"
    assert bank_ledger_name("EUR") == "Bankkonto EUR"


class TestHolderAdoptableBy:
  # The rule promote_psd2_cash_account applies before it takes over a row.
  IBAN = "SE4550000000058398257466"
  WANT = {"iban": IBAN, "currency": "SEK"}

  def test_takes_over_an_unclaimed_row_of_the_same_account_or_one_without_an_iban(self) -> None:
    assert holder_adoptable_by({"iban": "se45 5000 0000 0583 9825 7466", "currency": "SEK", "live": False}, self.WANT) is True
    assert holder_adoptable_by({"iban": None, "currency": "SEK", "live": False}, self.WANT) is True
    assert holder_adoptable_by({"iban": None, "currency": "SEK", "live": False}, {"iban": None, "currency": "sek"}) is True

  def test_never_takes_over_another_iban_another_currency_or_a_live_claim(self) -> None:
    assert holder_adoptable_by({"iban": "SE9912000000000000000001", "currency": "SEK", "live": False}, self.WANT) is False
    assert holder_adoptable_by({"iban": self.IBAN, "currency": "EUR", "live": False}, self.WANT) is False
    assert holder_adoptable_by({"iban": self.IBAN, "currency": "SEK", "live": True}, self.WANT) is False

  def test_an_account_without_an_iban_cannot_take_over_a_row_that_has_one(self) -> None:
    assert holder_adoptable_by({"iban": self.IBAN, "currency": "SEK", "live": False}, {"iban": None, "currency": "SEK"}) is False
    assert holder_adoptable_by({"iban": self.IBAN, "currency": "SEK", "live": False}, {"currency": "SEK"}) is False
