"""Ports of three small banking lib suites whose subjects were ported early (banking.api.01 / .03):

- src/lib/bank-sync/__tests__/initial-sync-error.test.ts (6 cases): classifyInitialSyncError.
- src/lib/bank-sync/__tests__/mirror-card-account.test.ts (8 cases): isMirrorCardAccount, isSyncedAccount, MIRROR_CARD_ACCOUNT_NAMES.
- src/lib/cash-accounts/__tests__/ledger-slots.test.ts (19 cases): overflowLedgerSlots, bankLedgerName,
  holderAdoptableBy, paymentDetailsPointAt, seededRowBelongsToAnother.
"""

from typing import Any

from api.cash_accounts.ledger_slots import bank_ledger_name, holder_adoptable_by, overflow_ledger_slots, payment_details_point_at, seeded_row_belongs_to_another
from api.cash_accounts.mirror_card_account import MIRROR_CARD_ACCOUNT_NAMES, is_mirror_card_account, is_synced_account
from api.open_banking.initial_sync_error import INITIAL_SYNC_DEFERRED, INITIAL_SYNC_INCOMPLETE, INITIAL_SYNC_TIMEOUT, classify_initial_sync_error


class TestClassifyInitialSyncError:
  def test_reads_the_deferred_code(self) -> None:
    assert classify_initial_sync_error(INITIAL_SYNC_DEFERRED) == "deferred"

  def test_reads_the_timeout_code(self) -> None:
    assert classify_initial_sync_error(INITIAL_SYNC_TIMEOUT) == "timeout"

  def test_reads_the_incomplete_code_the_bank_had_more_pages(self) -> None:
    assert classify_initial_sync_error(INITIAL_SYNC_INCOMPLETE) == "incomplete"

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
    assert INITIAL_SYNC_INCOMPLETE == "initial_sync_incomplete"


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
    assert is_mirror_card_account({"name": "BOKIO_Debit_Business", "iban": "SE4550000000058398257466"}) is False
    assert is_mirror_card_account({"name": "BOKIO_Debit_Business", "bban": "58398257466"}) is False

  def test_never_flags_an_unknown_account_without_identifiers(self) -> None:
    assert is_mirror_card_account({"name": "Kortkonto"}) is False
    assert is_mirror_card_account({"name": "bokio_debit_business"}) is False
    assert is_mirror_card_account({"name": None}) is False
    assert is_mirror_card_account({}) is False

  def test_keeps_the_known_name_list_explicit(self) -> None:
    assert sorted(MIRROR_CARD_ACCOUNT_NAMES) == ["BOKIO_Debit_Business", "SVEA_MQ_Debit_B2B"]


class TestIsSyncedAccount:
  def test_syncs_an_account_that_is_switched_on_a_missing_flag_counting_as_on(self) -> None:
    assert is_synced_account({"name": "Företagskonto", "iban": "SE1", "enabled": True}) is True
    assert is_synced_account({"name": "Företagskonto", "iban": "SE1"}) is True
    assert is_synced_account({"name": "Företagskonto", "iban": "SE1", "enabled": None}) is True

  def test_never_syncs_an_account_that_is_switched_off(self) -> None:
    assert is_synced_account({"name": "Sparkonto", "iban": "SE2", "enabled": False}) is False

  def test_never_syncs_a_mirror_card_account_even_one_an_old_row_still_has_switched_on(self) -> None:
    assert is_synced_account({"name": "SVEA_MQ_Debit_B2B", "enabled": True}) is False
    assert is_synced_account({"name": "BOKIO_Debit_Business"}) is False
    assert is_synced_account({"name": "SVEA_MQ_Debit_B2B", "enabled": False}) is False

  def test_syncs_a_card_account_that_has_its_own_iban_or_bban_like_any_other_account(self) -> None:
    assert is_synced_account({"name": "SVEA_MQ_Debit_B2B", "iban": "SE3", "enabled": True}) is True
    assert is_synced_account({"name": "SVEA_MQ_Debit_B2B", "bban": "1234", "enabled": True}) is True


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


# Two accounts of one SEB consent (fictitious numbers): an empty second account listed first, then the company's own.
SECOND: dict[str, Any] = {"iban": "SE0150000000055011112222", "bban": "55011112222", "currency": "SEK"}
OWN: dict[str, Any] = {"iban": "SE0250000000055013334444", "bban": "55013334444", "currency": "SEK"}


class TestPaymentDetailsPointAt:
  def test_finds_the_account_from_clearing_plus_account_number(self) -> None:
    assert payment_details_point_at({"clearing_number": "5501", "account_number": "3334444"}, OWN) is True
    assert payment_details_point_at({"clearing_number": "5501", "account_number": "3334444"}, SECOND) is False

  def test_takes_the_clearing_number_out_of_the_account_field_once_and_tolerates_a_digit_or_two_missing(self) -> None:
    assert payment_details_point_at({"clearing_number": "5501", "account_number": "5501 33344"}, OWN) is True
    assert payment_details_point_at({"clearing_number": "5501", "account_number": "5501 33344"}, SECOND) is False

  def test_matches_the_account_number_alone_when_the_iban_carries_no_clearing_number(self) -> None:
    handelsbanken = {"iban": "SE0360000000000123456789", "currency": "SEK"}
    assert payment_details_point_at({"clearing_number": "6123", "account_number": "123 456 789"}, handelsbanken) is True

  def test_ignores_details_too_short_to_tell_accounts_apart(self) -> None:
    assert payment_details_point_at({"clearing_number": None, "account_number": "4444"}, OWN) is False
    assert payment_details_point_at({"clearing_number": "5501", "account_number": None}, OWN) is False
    assert payment_details_point_at({}, OWN) is False


class TestSeededRowBelongsToAnother:
  SEEDED: dict[str, Any] = {"iban": None, "currency": "SEK", "clearing_number": "5501", "account_number": "3334444"}

  def test_leaves_the_seeded_row_to_the_account_its_details_name(self) -> None:
    assert seeded_row_belongs_to_another(self.SEEDED, SECOND, [SECOND, OWN]) is True
    assert seeded_row_belongs_to_another(self.SEEDED, OWN, [SECOND, OWN]) is False

  def test_matches_the_asking_account_by_bban_when_the_bank_gives_no_iban(self) -> None:
    own = {"bban": OWN["bban"], "currency": "SEK"}
    assert seeded_row_belongs_to_another(self.SEEDED, own, [{"bban": SECOND["bban"], "currency": "SEK"}, own]) is False

  def test_keeps_the_first_come_rule_when_no_account_or_more_than_one_matches(self) -> None:
    assert seeded_row_belongs_to_another({**self.SEEDED, "account_number": "9999999"}, SECOND, [SECOND, OWN]) is False
    twin = {"iban": "SE0450000000099013334444", "currency": "SEK"}
    assert seeded_row_belongs_to_another(self.SEEDED, SECOND, [SECOND, OWN, twin]) is False
    assert seeded_row_belongs_to_another({"iban": None, "currency": "SEK"}, SECOND, [SECOND, OWN]) is False

  def test_only_counts_accounts_in_the_seeded_rows_currency(self) -> None:
    assert seeded_row_belongs_to_another(self.SEEDED, SECOND, [SECOND, {**OWN, "currency": "EUR"}]) is False

  def test_leaves_the_seeded_row_to_the_account_its_printed_iban_names_when_it_has_no_number(self) -> None:
    printed = {"iban": None, "currency": "SEK", "clearing_number": None, "account_number": None, "payee_iban": "se02 5000 0000 0550 1333 4444"}
    assert seeded_row_belongs_to_another(printed, SECOND, [SECOND, OWN]) is True
    assert seeded_row_belongs_to_another(printed, OWN, [SECOND, OWN]) is False

  def test_keeps_the_first_come_rule_when_the_printed_iban_names_no_account_of_the_consent(self) -> None:
    elsewhere = {"iban": None, "currency": "SEK", "payee_iban": "SE9912000000000000000001"}
    assert seeded_row_belongs_to_another(elsewhere, SECOND, [SECOND, OWN]) is False

  def test_leaves_the_seeded_row_to_the_account_the_number_names_when_the_printed_iban_names_another(self) -> None:
    contradicting = {**self.SEEDED, "payee_iban": SECOND["iban"]}
    assert seeded_row_belongs_to_another(contradicting, SECOND, [SECOND, OWN]) is True
    assert seeded_row_belongs_to_another(contradicting, OWN, [SECOND, OWN]) is False
    # An account neither detail names never takes the row first.
    third = {"iban": "SE0550000000055015556666", "bban": "55015556666", "currency": "SEK"}
    assert seeded_row_belongs_to_another(contradicting, third, [third, SECOND, OWN]) is True

  def test_never_applies_to_a_row_with_an_iban_of_its_own(self) -> None:
    assert seeded_row_belongs_to_another({**self.SEEDED, "iban": OWN["iban"]}, SECOND, [SECOND, OWN]) is False
