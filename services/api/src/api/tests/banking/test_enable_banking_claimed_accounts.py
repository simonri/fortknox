"""Port of src/extensions/general/enable-banking/lib/__tests__/claimed-accounts.test.ts (25 cases): partitionByClaim,
partitionAccounts, describeMirrorCards, hasSelectableAccounts and describeClaimedElsewhere (api.open_banking.claimed_accounts, ported early by banking.api.03).
partition_by_claim answers the TS's `{own, claimedElsewhere}` as `(own, claimed_elsewhere)`, partition_accounts' `{own,
claimedElsewhere, mirrorCards}` as a tuple too."""

from typing import Any

from api.open_banking.claimed_accounts import describe_claimed_elsewhere, describe_mirror_cards, has_selectable_accounts, partition_accounts, partition_by_claim


def account(uid: str, **over: Any) -> dict[str, Any]:
  return {"currency": "SEK", "uid": uid, **over}


class TestPartitionByClaim:
  def test_keeps_unclaimed_accounts_in_the_main_list_and_moves_claimed_ones_aside(self) -> None:
    own1 = account("a", iban="SE1")
    own2 = account("b", iban="SE2", enabled=False)
    foreign = account("c", iban="SE3", enabled=False, claimed_by_company_id="company-b", claimed_by_company_name="Testbrand Holding AB")
    own, claimed_elsewhere = partition_by_claim([own1, foreign, own2])
    assert own == [own1, own2]
    assert claimed_elsewhere == [foreign]

  def test_treats_a_legacy_double_claim_no_flag_enabled_here_as_own(self) -> None:
    # The callback lets the active company's standing state outrank a sibling claim, so such an account carries no
    # flag: it must stay visible.
    legacy = account("a", iban="SE1", enabled=True)
    assert partition_by_claim([legacy])[0] == [legacy]
    assert partition_by_claim([legacy])[1] == []

  def test_keeps_a_flagged_account_visible_when_it_is_enabled_here(self) -> None:
    flagged_but_enabled = account("a", iban="SE1", enabled=True, claimed_by_company_id="x")
    flagged_no_enabled_field = account("b", iban="SE2", claimed_by_company_id="x")
    own, claimed_elsewhere = partition_by_claim([flagged_but_enabled, flagged_no_enabled_field])
    # enabled missing means enabled (back-compat default), so both stay own.
    assert own == [flagged_but_enabled, flagged_no_enabled_field]
    assert claimed_elsewhere == []

  def test_treats_a_carried_deselection_without_a_claim_as_own(self) -> None:
    deselected = account("a", iban="SE1", enabled=False, deselected_elsewhere=True)
    assert partition_by_claim([deselected])[0] == [deselected]

  def test_preserves_order_within_each_partition_and_handles_an_empty_list(self) -> None:
    assert partition_by_claim([]) == ([], [])
    rows = [account(n, enabled=False, **({"claimed_by_company_id": "x"} if i % 2 else {})) for i, n in enumerate(["1", "2", "3", "4"])]
    own, claimed_elsewhere = partition_by_claim(rows)
    assert [a["uid"] for a in own] == ["1", "3"]
    assert [a["uid"] for a in claimed_elsewhere] == ["2", "4"]


class TestPartitionAccounts:
  def test_leaves_a_card_account_that_is_off_out_of_the_listed_and_counted_accounts(self) -> None:
    # crm#1097, a Svea connection after the card account was switched off: its details listed it as "Synkas ej" with its
    # own balance, counted in "2 av 3 konton synkas".
    main = account("a", name="Företagskonto", iban="SE1", enabled=True, balance=1000)
    savings = account("b", name="Sparkonto", iban="SE2", enabled=True, balance=500)
    card = account("c", name="SVEA_MQ_Debit_B2B", enabled=False, balance=100)
    own, claimed_elsewhere, mirror_cards = partition_accounts([main, card, savings])
    assert own == [main, savings]
    assert len([a for a in own if a.get("enabled") is not False]) == 2
    assert mirror_cards == [card]
    assert claimed_elsewhere == []

  def test_sets_aside_a_card_account_switched_on_before_the_rule_too_never_a_choice_on_or_off(self) -> None:
    card = account("c", name="BOKIO_Debit_Business", enabled=True)
    assert partition_accounts([card]) == ([], [], [card])

  def test_keeps_a_card_account_with_its_own_iban_or_bban_as_an_account_of_its_own(self) -> None:
    with_iban = account("d", name="SVEA_MQ_Debit_B2B", iban="SE4", enabled=False)
    with_bban = account("e", name="SVEA_MQ_Debit_B2B", bban="1234", enabled=False)
    own, _, mirror_cards = partition_accounts([with_iban, with_bban])
    assert own == [with_iban, with_bban]
    assert mirror_cards == []

  def test_takes_the_card_out_before_the_claim_split_so_a_claim_flag_cannot_hide_it_in_the_disclosure(self) -> None:
    flagged_card = account("f", name="SVEA_MQ_Debit_B2B", enabled=False, claimed_by_company_id="x")
    claimed = account("g", iban="SE5", enabled=False, claimed_by_company_id="x")
    assert partition_accounts([flagged_card, claimed]) == ([], [claimed], [flagged_card])

  def test_splits_by_claim_exactly_like_partition_by_claim_when_no_card_account_is_present(self) -> None:
    rows = [
      account("1", iban="SE1"),
      account("2", iban="SE2", enabled=False, claimed_by_company_id="x"),
      account("3", iban="SE3", enabled=False),
    ]
    own, claimed_elsewhere, mirror_cards = partition_accounts(rows)
    assert (own, claimed_elsewhere) == partition_by_claim(rows)
    assert mirror_cards == []
    assert partition_accounts([]) == ([], [], [])


class TestDescribeMirrorCards:
  def test_says_why_a_card_account_that_is_off_is_not_fetched(self) -> None:
    cards = [account("c", name="SVEA_MQ_Debit_B2B", enabled=False)]
    assert describe_mirror_cards(cards) == "Kortkontot SVEA_MQ_Debit_B2B hämtas inte: kortköpen finns redan på huvudkontot."

  def test_says_the_same_of_a_card_account_an_old_row_still_has_switched_on_no_sync_fetches_it(self) -> None:
    cards = [account("c", name="BOKIO_Debit_Business")]
    assert describe_mirror_cards(cards) == "Kortkontot BOKIO_Debit_Business hämtas inte: kortköpen finns redan på huvudkontot."

  def test_uses_the_plural_for_several_card_accounts_and_names_each(self) -> None:
    cards = [account("c", name="SVEA_MQ_Debit_B2B", enabled=False), account("d", name="BOKIO_Debit_Business", enabled=False)]
    assert describe_mirror_cards(cards) == "Kortkontona SVEA_MQ_Debit_B2B, BOKIO_Debit_Business hämtas inte: kortköpen finns redan på huvudkontot."

  def test_returns_an_empty_string_for_no_card_accounts(self) -> None:
    assert describe_mirror_cards([]) == ""


class TestHasSelectableAccounts:
  claimed = account("c", iban="SE3", enabled=False, claimed_by_company_id="company-b")

  def test_is_false_when_every_account_is_already_booked_by_another_company(self) -> None:
    assert has_selectable_accounts([self.claimed]) is False

  def test_is_false_for_a_consent_that_carries_no_accounts_at_all(self) -> None:
    assert has_selectable_accounts([]) is False
    assert has_selectable_accounts(None) is False
    # `undefined` and `null` are both None here.
    assert has_selectable_accounts(None) is False

  def test_is_true_as_soon_as_one_account_is_this_companys_to_pick_checked_or_not(self) -> None:
    assert has_selectable_accounts([self.claimed, account("a", iban="SE1", enabled=False)]) is True
    assert has_selectable_accounts([account("b", enabled=False, deselected_elsewhere=True)]) is True

  def test_is_false_when_the_only_account_is_a_card_account_that_mirrors_the_main_account(self) -> None:
    # Never a choice (lib/bank-sync/mirror-card-account.ts): a consent holding nothing else has nothing to pick.
    card = account("d", name="SVEA_MQ_Debit_B2B", enabled=False)
    assert has_selectable_accounts([card]) is False
    assert has_selectable_accounts([card, self.claimed]) is False
    assert has_selectable_accounts([card, account("f", name="Företagskonto", iban="SE4", enabled=False)]) is True

  def test_never_counts_a_card_account_as_selectable_even_one_switched_on_before_the_rule(self) -> None:
    assert has_selectable_accounts([account("g", name="BOKIO_Debit_Business", enabled=True)]) is False

  def test_counts_a_flagged_account_that_syncs_here_as_selectable_the_same_way_the_picker_lists_it(self) -> None:
    assert has_selectable_accounts([account("e", enabled=True, claimed_by_company_id="company-b")]) is True


class TestDescribeClaimedElsewhere:
  def test_names_the_claimant_when_every_account_belongs_to_the_same_company(self) -> None:
    rows = [
      account("a", claimed_by_company_id="x", claimed_by_company_name="Testbrand AB"),
      account("b", claimed_by_company_id="x", claimed_by_company_name="Testbrand AB"),
    ]
    assert describe_claimed_elsewhere(rows) == "2 konton synkas i Testbrand AB"

  def test_uses_the_singular_noun_for_one_account(self) -> None:
    rows = [account("a", claimed_by_company_id="x", claimed_by_company_name="Testbrand AB")]
    assert describe_claimed_elsewhere(rows) == "1 konto synkas i Testbrand AB"

  def test_falls_back_to_a_generic_phrase_when_claimants_differ_or_a_name_is_missing(self) -> None:
    mixed = [
      account("a", claimed_by_company_id="x", claimed_by_company_name="Testbrand AB"),
      account("b", claimed_by_company_id="y", claimed_by_company_name="Testbrand Holding AB"),
    ]
    assert describe_claimed_elsewhere(mixed) == "2 konton synkas i andra bolag"
    unnamed = [account("a", claimed_by_company_id="x")]
    assert describe_claimed_elsewhere(unnamed) == "1 konto synkas i ett annat bolag"

  def test_does_not_merge_two_different_companies_that_share_a_display_name(self) -> None:
    same_name_different_ids = [
      account("a", claimed_by_company_id="x", claimed_by_company_name="Testbrand AB"),
      account("b", claimed_by_company_id="y", claimed_by_company_name="Testbrand AB"),
    ]
    assert describe_claimed_elsewhere(same_name_different_ids) == "2 konton synkas i andra bolag"

  def test_returns_an_empty_string_for_no_accounts(self) -> None:
    assert describe_claimed_elsewhere([]) == ""
