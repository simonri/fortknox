"""Port of src/lib/reports/ne-bilaga/__tests__/ne-engine.test.ts (48 cases, the two it.each as 38 parametrizations): the BAS
account ranges behind rutor R1-R11."""

import re
from collections import defaultdict

import pytest
from api.accounts.bas_data import BAS_REFERENCE
from api.tax.ne_bilaga.engine import NE_ACCOUNT_RANGES, ne_ruta_for_account

CREDIT = -100  # an income balance (debit - credit < 0)
DEBIT = 100  # a cost balance

# The BAS kopplingstabell NE_EJ_K1 (NE_EJ_K1-Intervall-231002.xlsx, bas.se/kontoplaner/sru/), column "Konton i BAS 2023",
# transcribed with plain hyphens. (+) means the row takes the account when its balance is an income, (-) when it is a cost. R1
# and R2 share 30xx-37xx and 39xx: the ruta follows the account's VAT status. R3 lists no account.
OFFICIAL: dict[str, str] = {
  "R1": "30xx-37xx, 39xx",
  "R2": "30xx-37xx, 39xx",
  "R4": "38xx, 801x, 802x(+), 803x(+), 811x, 812x(+), 813x(+), 820x, 821x, 822x(+), 823x(+), 824x(+), 825x, 826x, 829x(+), 830x, "
  + "831x, 832x(+), 833x(+), 834x, 835x(+), 836x, 839x, 843x(+), 844x, 845x(+), 849x(+), 881x(+), 886x(+), 888x(+), 889x(+)",
  "R5": "40xx-49xx",
  "R6": "50xx-69xx",
  "R7": "70xx-76xx",
  "R8": "774x, 779x, 79xx, 802x(-), 803x(-), 807x, 808x, 812x(-), 813x(-), 817x, 818x, 822x(-), 823x, 824x(-), 827x, 828x, 829x(-), "
  + "832x(-), 833x(-), 835x(-), 837x, 838x, 840x, 841x, 842x, 843x(-), 845x(-), 846x, 848x, 849x(-), 881x(-), 886x(-), 888x(-), 889x(-), "
  + "89xx (exkl. 899x)",
  "R9": "772x, 777x, 782x, 784x, 885x",
  "R10": "771x, 773x, 776x, 778x, 781x, 783x, 885x",
}


def expand(spec: str) -> list[str]:
  """The account numbers of "40xx-49xx", "38xx", "801x" or "89xx (exkl. 899x)"."""
  match = re.fullmatch(r"(\d{2,3})x{1,2}(?:-(\d{2})xx)?(?: \(exkl\. (\d{3})x\))?(?:\([+-]\))?", spec)
  assert match, f"unparsed spec {spec!r}"
  first, last, excluded = match[1], match[2] or match[1], match[3]
  numbers = range(int(first.ljust(4, "0")), int(last.ljust(4, "9")) + 1)
  return [str(n) for n in numbers if excluded is None or not str(n).startswith(excluded)]


def official_rutor() -> dict[str, tuple[set[str], set[str]]]:
  """Per account: the rutor the official table allows for an income and for a cost balance."""
  rutor: defaultdict[str, tuple[set[str], set[str]]] = defaultdict(lambda: (set(), set()))
  for ruta, specs in OFFICIAL.items():
    for spec in specs.split(", "):
      for account in expand(spec):
        income, cost = rutor[account]
        if "(-)" not in spec:
          income.add(ruta)
        if "(+)" not in spec:
          cost.add(ruta)
  return dict(rutor)


BAS_RESULT_ACCOUNTS = [a["account_number"] for a in BAS_REFERENCE if a["account_number"][0] in "345678" and not a["account_number"].startswith("899")]


class TestNeAccountRanges:
  def test_are_four_digit_sorted_and_disjoint_so_order_cannot_matter(self) -> None:
    for r in NE_ACCOUNT_RANGES:
      assert re.fullmatch(r"\d{4}", r.start)
      assert re.fullmatch(r"\d{4}", r.end)
      assert r.start <= r.end
    for before, after in zip(NE_ACCOUNT_RANGES, NE_ACCOUNT_RANGES[1:], strict=False):
      assert before.end < after.start

  def test_cover_every_bas_2026_class_3_8_account_the_official_table_lists_exactly_once_and_no_other(self) -> None:
    assert len(BAS_RESULT_ACCOUNTS) > 700
    official = official_rutor()
    wrong = {a: hits for a in BAS_RESULT_ACCOUNTS if (hits := sum(r.start <= a <= r.end for r in NE_ACCOUNT_RANGES)) != (1 if a in official else 0)}
    assert wrong == {}

  def test_never_map_899x_the_booked_result_itself(self) -> None:
    assert ne_ruta_for_account("8990", CREDIT) is None
    assert ne_ruta_for_account("8999", DEBIT) is None

  def test_follow_the_official_bas_kopplingstabell_for_every_bas_2026_class_3_8_account(self) -> None:
    official = official_rutor()
    mismatches: list[str] = []
    for account in BAS_RESULT_ACCOUNTS:
      on_income, on_cost = ne_ruta_for_account(account, CREDIT), ne_ruta_for_account(account, DEBIT)
      if account not in official:
        # Absent from the table (8820, 8830, 8840): no ruta, so the SRU file is refused.
        if on_income is not None or on_cost is not None:
          mismatches.append(f"{account}: not in the table, mapped to {on_income}/{on_cost}")
        continue
      income, cost = official[account]
      if on_income not in income:
        mismatches.append(f"{account} income: {on_income}")
      if on_cost not in cost:
        mismatches.append(f"{account} cost: {on_cost}")
    assert mismatches == []


class TestNeRutaForAccount:
  @pytest.mark.parametrize(
    ("account", "ruta"),
    [
      ("3001", "R1"),
      ("3004", "R2"),  # Försäljning inom Sverige, momsfri
      ("3100", "R2"),
      ("3105", "R1"),  # export
      ("3108", "R1"),
      ("3211", "R1"),  # VMB: momspliktig, R3 has no BAS account
      ("3231", "R1"),  # omvänd moms
      ("3404", "R2"),  # Egna uttag, momsfria
      ("3610", "R1"),
      ("3740", "R1"),
      ("3800", "R4"),
      ("3910", "R2"),
      ("3913", "R1"),  # Frivilligt momspliktiga hyresintäkter
      ("3914", "R1"),  # Övriga momspliktiga hyresintäkter
      ("3990", "R2"),
    ],
  )
  def test_maps_an_income_account(self, account: str, ruta: str) -> None:
    assert ne_ruta_for_account(account, CREDIT) == ruta

  @pytest.mark.parametrize(
    ("account", "ruta"),
    [
      ("4010", "R5"),
      ("6991", "R6"),
      ("6992", "R6"),
      ("6999", "R6"),
      ("7010", "R7"),
      ("7710", "R10"),
      ("7720", "R9"),
      ("7740", "R8"),
      ("7770", "R9"),
      ("7820", "R9"),
      ("7821", "R9"),
      ("7824", "R9"),
      ("7829", "R9"),
      ("7832", "R10"),
      ("7840", "R9"),
      ("7960", "R8"),
      ("7970", "R8"),
      ("8410", "R8"),
      ("8850", "R10"),  # överavskrivningar, group account: asset class unknown
      ("8851", "R10"),  # överavskrivningar, immateriella
      ("8852", "R9"),  # överavskrivningar, byggnader och markanläggningar
      ("8853", "R10"),  # överavskrivningar, maskiner och inventarier
      ("8910", "R8"),
    ],
  )
  def test_maps_a_cost_account(self, account: str, ruta: str) -> None:
    assert ne_ruta_for_account(account, DEBIT) == ruta

  def test_maps_8210_and_8390_to_r4(self) -> None:
    assert ne_ruta_for_account("8210", CREDIT) == "R4"
    assert ne_ruta_for_account("8390", CREDIT) == "R4"

  def test_splits_a_plus_minus_account_by_the_sign_of_its_balance(self) -> None:
    assert ne_ruta_for_account("8331", CREDIT) == "R4"
    assert ne_ruta_for_account("8336", DEBIT) == "R8"
    assert ne_ruta_for_account("8860", CREDIT) == "R4"
    assert ne_ruta_for_account("8860", DEBIT) == "R8"

  def test_maps_885x_by_asset_class_whatever_the_sign_the_group_account_8850_to_r10(self) -> None:
    assert ne_ruta_for_account("8850", CREDIT) == "R10"
    assert ne_ruta_for_account("8852", CREDIT) == "R9"

  def test_maps_88xx_exactly_as_ne_ej_k1_880x_882x_884x_and_887x_have_no_ruta(self) -> None:
    for account in ("8800", "8809", "8820", "8830", "8840", "8849", "8870", "8879"):
      assert ne_ruta_for_account(account, CREDIT) is None
      assert ne_ruta_for_account(account, DEBIT) is None
    assert ne_ruta_for_account("8811", DEBIT) == "R8"
    assert ne_ruta_for_account("8869", CREDIT) == "R4"
    assert ne_ruta_for_account("8880", DEBIT) == "R8"
    assert ne_ruta_for_account("8899", CREDIT) == "R4"

  def test_keeps_a_contra_balance_in_the_accounts_own_ruta(self) -> None:
    # Lämnade rabatter (debit) reduce R1; a credit on a cost account reduces R6.
    assert ne_ruta_for_account("3730", DEBIT) == "R1"
    assert ne_ruta_for_account("6991", CREDIT) == "R6"

  def test_returns_none_for_an_account_no_range_covers(self) -> None:
    assert ne_ruta_for_account("7750", DEBIT) is None
    assert ne_ruta_for_account("8470", DEBIT) is None
    assert ne_ruta_for_account("1930", DEBIT) is None
    assert ne_ruta_for_account("30011", CREDIT) is None
