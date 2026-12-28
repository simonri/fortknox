"""Port of src/lib/bokslut/forenklat-arsbokslut/__tests__/account-mapping.test.ts (10 cases)."""

import pytest
from api.accounts.bas_data import BAS_REFERENCE
from api.bookkeeping.form_accounts import FORM_SEEDED_ACCOUNTS
from api.closing.forenklat_arsbokslut.account_mapping import K1_ACCOUNT_RANGES, K1_EXCLUDED_RANGES, k1_exclusion_for_account, k1_post_for_account
from api.closing.forenklat_arsbokslut.bilaga2 import BALANSRAKNING_LAYOUT, RESULTATRAKNING_LAYOUT


def ranges_of(number: str) -> int:
  """How many post ranges and excluded ranges hold the account."""
  return sum(r.start <= number <= r.end for r in (*K1_ACCOUNT_RANGES, *K1_EXCLUDED_RANGES))


class TestBasToBilaga2:
  def test_puts_every_bas_2026_account_in_classes_1_to_8_in_exactly_one_post_or_one_excluded_range(self) -> None:
    accounts = [*(account["account_number"] for account in BAS_REFERENCE), *FORM_SEEDED_ACCOUNTS]
    statement_accounts = [number for number in accounts if "1000" <= number <= "8999"]
    assert len(statement_accounts) > 1000
    assert [number for number in statement_accounts if ranges_of(number) != 1] == []

  def test_covers_every_four_digit_number_from_1000_to_8999_exactly_once_so_a_custom_account_is_never_lost(self) -> None:
    assert [number for number in range(1000, 9000) if ranges_of(str(number)) != 1] == []

  def test_reaches_every_post_of_the_layout_except_arets_over_underskott_which_the_engine_reads_off_the_closing_account(self) -> None:
    targets = {post for r in K1_ACCOUNT_RANGES for post in (r.credit, r.debit)}
    posts = [row.key for row in (*RESULTATRAKNING_LAYOUT, *BALANSRAKNING_LAYOUT) if row.kind == "post"]
    assert [post for post in posts if post not in targets] == ["aretsOverUnderskott"]

  @pytest.mark.parametrize(
    ("post", "balance", "numbers"),
    [
      ("medlemsavgifter", -100, "3901"),
      ("gavorOchBidrag", -100, "3980 3981 3985 3987 3988 3989 3993"),
      ("ovrigaVerksamhetsintakter", -100, "3902"),
      ("forsaljningsintakter", -100, "3004"),
      ("ovrigaIntakter", -100, "3994"),
      ("verksamhetskostnader", 100, "6710"),
      ("forsaljningskostnader", 100, "4010"),
      ("ovrigaExternaKostnader", 100, "5010"),
      ("personalkostnader", 100, "7510"),
      ("avOchNedskrivningar", 100, "7832"),
      ("ovrigaKostnader", 100, "7970"),
      ("balanseradeOverUnderskott", -100, "2060 2067 2068 2070 2071 2072"),
      ("ovrigaSkulder", -100, "2972 2420"),
      ("skatteskulder", -100, "2611 2731"),
      ("leverantorsskulder", -100, "2440"),
      ("laneskulder", -100, "2350"),
      ("ovrigaFordringar", 100, "1480 1790"),
      ("kassaOchBank", 100, "1930"),
    ],
  )
  def test_maps_the_forening_accounts_the_issue_names(self, post: str, balance: int, numbers: str) -> None:
    assert {k1_post_for_account(number, balance) for number in numbers.split()} == {post}

  def test_sends_a_financial_account_to_income_or_cost_by_its_own_sign_never_netting_accounts(self) -> None:
    assert k1_post_for_account("8310", -100) == "finansiellaIntakter"
    assert k1_post_for_account("8410", 100) == "finansiellaKostnader"
    assert k1_post_for_account("8220", -100) == "finansiellaIntakter"
    assert k1_post_for_account("8220", 100) == "finansiellaKostnader"

  def test_excludes_avsattningar_other_forms_equity_and_the_result_accounts(self) -> None:
    assert k1_exclusion_for_account("2210") == "avsattning"
    assert k1_exclusion_for_account("2290") == "avsattning"
    assert k1_exclusion_for_account("2010") == "other_form_equity"
    assert k1_exclusion_for_account("2081") == "other_form_equity"
    assert k1_exclusion_for_account("2099") == "other_form_equity"
    assert k1_exclusion_for_account("8999") == "result_account"
    assert k1_exclusion_for_account("2067") is None
    assert k1_post_for_account("2210", -100) is None

  def test_ignores_what_is_not_a_four_digit_account(self) -> None:
    assert k1_post_for_account("193", 100) is None
    assert k1_post_for_account("19300", 100) is None
    assert k1_exclusion_for_account("abcd") is None


class TestTheBilaga2Layout:
  def test_lists_the_resultatrakning_in_bfns_order(self) -> None:
    assert [row.label for row in RESULTATRAKNING_LAYOUT] == [
      "Intäkter",
      "Medlemsavgifter",
      "Gåvor och bidrag",
      "Övriga verksamhetsintäkter",
      "Försäljningsintäkter",
      "Övriga intäkter",
      "Summa intäkter",
      "Kostnader",
      "Verksamhetskostnader",
      "Försäljningskostnader",
      "Övriga externa kostnader",
      "Personalkostnader",
      "Av- och nedskrivningar av materiella och immateriella anläggningstillgångar",
      "Övriga kostnader",
      "Summa kostnader",
      "Verksamhetens över-/underskott",
      "Finansiella intäkter",
      "Finansiella kostnader",
      "Över-/underskott efter finansiella poster",
      "Bokslutsdispositioner",
      "Skatt",
      "Årets över-/underskott",
    ]

  def test_lists_the_balansrakning_in_bfns_order(self) -> None:
    assert [row.label for row in BALANSRAKNING_LAYOUT] == [
      "Tillgångar",
      "Immateriella anläggningstillgångar",
      "Byggnader och mark",
      "Inventarier",
      "Varulager",
      "Kundfordringar",
      "Övriga fordringar",
      "Finansiella placeringar",
      "Kassa och bank",
      "Summa tillgångar",
      "Eget kapital",
      "Balanserade över-/underskott",
      "Årets över-/underskott",
      "Summa eget kapital",
      "Obeskattade reserver",
      "Skulder",
      "Låneskulder",
      "Leverantörsskulder",
      "Skatteskulder",
      "Övriga skulder",
      "Summa skulder",
      "Summa eget kapital och skulder",
    ]

  def test_marks_the_rubriker_which_bfn_does_not_allow_to_be_renamed(self) -> None:
    rubriker = [row.label for row in (*RESULTATRAKNING_LAYOUT, *BALANSRAKNING_LAYOUT) if row.kind == "rubrik"]
    assert rubriker == ["Intäkter", "Kostnader", "Tillgångar", "Eget kapital", "Skulder"]
