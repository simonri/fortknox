"""Ports of src/lib/bookkeeping/__tests__/bas-reference.test.ts (40; its ACCOUNT_CLASS_LABELS case is the web's,
apps/web/src/lib/bookkeeping/bas-account-numbers.test.ts) and bas-ef-equity-accounts.test.ts (6) at f55bc8614, on
api.accounts.bas_reference."""

import re

import pytest
from api.accounts.bas_reference import BAS_REFERENCE, get_bas_reference, is_standard_bas_account
from api.accounts.bas_types import BASReferenceAccount


def _ref(number: str) -> BASReferenceAccount:
  account = get_bas_reference(number)
  assert account is not None, f"{number} missing from BAS reference"
  return account


def _in_class(account_class: int) -> list[BASReferenceAccount]:
  return [a for a in BAS_REFERENCE if a["account_class"] == account_class]


class TestDataIntegrity:
  def test_contains_the_expected_number_of_accounts(self) -> None:
    assert 1250 <= len(BAS_REFERENCE) <= 1300

  def test_has_no_duplicate_account_numbers(self) -> None:
    numbers = [a["account_number"] for a in BAS_REFERENCE]
    assert len(set(numbers)) == len(numbers)

  def test_account_class_matches_the_first_digit(self) -> None:
    assert [a["account_number"] for a in BAS_REFERENCE if str(a["account_class"]) != a["account_number"][0]] == []

  def test_account_group_matches_the_first_two_digits(self) -> None:
    assert [a["account_number"] for a in BAS_REFERENCE if a["account_group"] != a["account_number"][:2]] == []

  def test_every_account_has_an_sru_code(self) -> None:
    assert [a["account_number"] for a in BAS_REFERENCE if a["sru_code"] is None] == []

  def test_every_account_has_a_description(self) -> None:
    assert [a["account_number"] for a in BAS_REFERENCE if not (a["description"] or "").strip()] == []

  def test_no_name_or_description_has_a_concatenated_group_header(self) -> None:
    header = re.compile(r"\s[0-9]{2,}\s+[A-ZÅÄÖ]{2,}")
    assert [a["account_number"] for a in BAS_REFERENCE if header.search(a["account_name"]) or header.search(a["description"] or "")] == []

  def test_swedish_names_and_descriptions_keep_their_diacritics(self) -> None:
    """A word written without å, ä and ö that is spelled with them elsewhere in the data, or in the list of common
    words, is an ASCII-ified copy (utanfor for utanför), unless it is real both ways (#3518)."""
    fold = str.maketrans("åäö", "aao")
    common = "för över på från när är år får rätt möbler äldre bokförs utgör förvärv öret öreskillnad bruttolönen affärsrelaterade måltider".split()
    homographs = {"har", "var", "vara", "sa", "far", "bar", "lag", "mal"}
    words = [w for a in BAS_REFERENCE for w in re.findall(r"[a-zåäö]+", f"{a['account_name']} {a['description'] or ''}".lower())]
    spelled = {w.translate(fold) for w in [*words, *common] if re.search("[åäö]", w)}
    assert {w for w in words if not re.search("[åäö]", w) and w in spelled and w not in homographs} == set()

  def test_every_account_has_a_valid_account_type(self) -> None:
    assert {a["account_type"] for a in BAS_REFERENCE} <= {"asset", "liability", "equity", "revenue", "expense", "untaxed_reserves"}

  def test_every_account_has_a_valid_normal_balance(self) -> None:
    assert {a["normal_balance"] for a in BAS_REFERENCE} <= {"debit", "credit"}

  def test_all_account_numbers_are_4_digits(self) -> None:
    assert [a["account_number"] for a in BAS_REFERENCE if not re.fullmatch("[0-9]{4}", a["account_number"])] == []


@pytest.mark.parametrize("number", ["1400", "1580", "3109", "4100", "4990", "7834", "7835", "7910", "8710"])
def test_non_standard_accounts_are_not_in_the_catalog(number: str) -> None:
  assert is_standard_bas_account(number) is False


class TestBas2026Kontogrupp12:
  """BAS 2026 freed the heads 1230/1240/1250/1260 and retired their sub-accounts (#2413)."""

  @pytest.mark.parametrize("number", ["1241", "1242", "1251", "1261"])
  def test_a_retired_account_is_not_in_the_catalog(self, number: str) -> None:
    assert is_standard_bas_account(number) is False

  @pytest.mark.parametrize(("head", "contra"), [("1240", "1249"), ("1250", "1259"), ("1260", "1269")])
  def test_the_contra_account_is_named_after_the_free_head(self, head: str, contra: str) -> None:
    head_name, contra_name = _ref(head)["account_name"], _ref(contra)["account_name"]
    assert head_name.startswith("(Fritt konto för ")
    subject = head_name[len("(Fritt konto för ") : -1]
    assert f"(fritt konto för {subject})" in contra_name
    assert contra_name.startswith("Ackumulerade avskrivningar")
    assert not re.search(r"bilar|datorer|inventarier och verktyg$", contra_name.lower())


class TestClass2AccountType:
  def test_20xx_accounts_are_equity(self) -> None:
    assert {a["account_type"] for a in BAS_REFERENCE if a["account_group"] == "20"} == {"equity"}

  def test_21xx_accounts_are_untaxed_reserves(self) -> None:
    assert {a["account_type"] for a in BAS_REFERENCE if a["account_group"] == "21"} == {"untaxed_reserves"}

  def test_22xx_to_29xx_accounts_are_liability(self) -> None:
    assert {a["account_type"] for a in _in_class(2) if a["account_group"] >= "22"} == {"liability"}


class TestNormalBalance:
  @pytest.mark.parametrize(
    ("number", "expected"),
    [
      # Class 8: Ränteintäkter, Räntekostnader, Skatt, Bokslutsdispositioner.
      ("8310", "credit"),
      ("8410", "debit"),
      ("8910", "debit"),
      ("8810", "credit"),
      # Contra accounts: ack. avskrivningar, egna varuuttag, öresutjämning; and balanserad vinst.
      ("1119", "credit"),
      ("1229", "credit"),
      ("2011", "debit"),
      ("3740", "debit"),
      ("1299", "credit"),
      ("2091", "credit"),
    ],
  )
  def test_the_named_accounts(self, number: str, expected: str) -> None:
    assert _ref(number)["normal_balance"] == expected

  def test_every_contra_asset_account_in_class_1_has_credit_balance(self) -> None:
    name = re.compile(r"^(Ackumulerade (av|ned)skrivningar|Nedskrivning(ar)? av|Värdereglering)", re.IGNORECASE)
    contra = [a for a in _in_class(1) if name.search(a["account_name"])]
    assert len(contra) > 40
    assert [a["account_number"] for a in contra if a["normal_balance"] != "credit"] == []

  def test_every_equity_account_has_credit_balance_except_the_owner_withdrawals(self) -> None:
    withdrawals = {"2011", "2013", "2021", "2023", "2031", "2033", "2041", "2043"}
    equity = [a for a in BAS_REFERENCE if a["account_type"] == "equity"]
    assert equity
    assert [a["account_number"] for a in equity if a["account_number"] not in withdrawals and a["normal_balance"] != "credit"] == []


class TestK2ExcludedAccounts:
  EXCLUDED = ("1010 1011 1012 1018 1019 1081 1370 1518 2089 2092 2096 2240 2448 3940 7940 8290 8291 8295 8320 8321 8325 8417 8450 8451 8455 8480 8940").split()

  def test_known_k2_excluded_accounts_are_marked(self) -> None:
    assert [n for n in self.EXCLUDED if _ref(n)["k2_excluded"] is not True] == []

  def test_common_accounts_are_not_marked(self) -> None:
    assert [n for n in ("1510", "1930", "2440", "3001", "4010", "5010", "7010", "8310") if _ref(n)["k2_excluded"] is not False] == []

  def test_the_total_count_is_27(self) -> None:
    assert len([a for a in BAS_REFERENCE if a["k2_excluded"]]) == 27


class TestHelpers:
  def test_get_bas_reference_returns_the_account(self) -> None:
    assert (_ref("1930")["account_name"], _ref("1930")["account_type"]) == ("Företagskonto", "asset")

  def test_get_bas_reference_returns_none_for_an_unknown_account(self) -> None:
    assert get_bas_reference("9999") is None

  def test_is_standard_bas_account_for_standard_accounts(self) -> None:
    assert [is_standard_bas_account(n) for n in ("1510", "3001", "8999")] == [True, True, True]

  def test_is_standard_bas_account_for_non_standard_accounts(self) -> None:
    assert [is_standard_bas_account(n) for n in ("9999", "0000")] == [False, False]


@pytest.mark.parametrize(("account_class", "low", "high"), [(1, 220, 240), (2, 255, 275), (3, 90, 110)])
def test_the_class_distribution(account_class: int, low: int, high: int) -> None:
  assert low <= len(_in_class(account_class)) <= high


class TestEnskildFirmaEquityAccounts:
  """The enskild firma equity block is the official BAS one, without 2012: a program convention, not in BAS 2026 (#1409),
  that would leak into every backfilled chart, SIE export and SRU file."""

  def test_carries_exactly_the_official_block_for_delagare_1(self) -> None:
    assert [n for n in ("2010", "2011", "2013", "2017", "2018", "2019") if get_bas_reference(n) is None] == []

  def test_does_not_carry_2012(self) -> None:
    assert get_bas_reference("2012") is None

  def test_keeps_the_skattekonto_asset_account(self) -> None:
    assert _ref("1630")["account_type"] == "asset"

  def test_shares_the_equity_sru_code_across_the_sub_accounts(self) -> None:
    assert {_ref(n)["sru_code"] for n in ("2011", "2013", "2018")} == {_ref("2010")["sru_code"]}


class TestPeriodiseringsfondAccounts:
  def test_offers_the_generic_account_plus_the_year_tagged_block(self) -> None:
    assert "Periodiseringsfond" in _ref("2110")["account_name"]
    assert "2026" in _ref("2126")["account_name"]

  def test_does_not_carry_2113(self) -> None:
    assert get_bas_reference("2113") is None
