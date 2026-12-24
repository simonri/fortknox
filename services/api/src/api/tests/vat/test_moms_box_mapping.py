"""src/lib/vat/__tests__/moms-box-mapping.test.ts: the one table of BAS accounts and momsdeklaration rutor, and the lists
derived from it."""

from typing import get_args

from api.bookkeeping.vat_entries import RC_BASIS_ACCOUNTS
from api.reports.service import ACCOUNT_RUTA
from api.reports.vat_filing_gate import RC_BASIS_ACCOUNTS_BY_RATE
from api.vat.moms_box_mapping import (
  ACCOUNT_TO_BOX,
  BOX_LABELS,
  VAT_ACCOUNT_TABLE,
  VILANDE_VAT_ACCOUNTS,
  MomsBox,
  VatBasisKind,
  get_box_for_account,
  is_declaration_vat_account,
  vat_basis_account,
)


def boxes(*accounts: str) -> list[str | None]:
  return [ACCOUNT_TO_BOX.get(account) for account in accounts]


class TestAccountToBox:
  def test_has_a_label_for_every_box_used_in_the_map(self) -> None:
    assert all(BOX_LABELS[box] for box in ACCOUNT_TO_BOX.values())
    assert set(BOX_LABELS) == set(get_args(MomsBox.__value__))

  def test_maps_all_known_revenue_accounts_to_a_sales_box(self) -> None:
    assert boxes("3001", "3002", "3003", "3108", "3308", "3105", "3305") == ["05", "05", "05", "35", "39", "36", "40"]

  def test_maps_domestic_reverse_charge_sales_accounts_to_ruta_41(self) -> None:
    assert boxes("3231", "3232", "3233") == ["41", "41", "41"]

  def test_maps_all_output_vat_accounts_including_parent_summary(self) -> None:
    assert boxes("2610", "2611", "2620", "2630", "2614", "2624", "2634") == ["10", "10", "11", "12", "30", "31", "32"]

  def test_maps_all_input_vat_accounts_including_parent_and_domestic_rc(self) -> None:
    assert boxes("2640", "2641", "2645", "2647", "2649") == ["48"] * 5

  def test_maps_no_vilande_account_to_a_ruta_its_moms_is_declared_once_moved(self) -> None:
    for account in ("2618", "2628", "2638", "2648"):
      assert account in VILANDE_VAT_ACCOUNTS
      assert account not in ACCOUNT_TO_BOX
      assert account not in VAT_ACCOUNT_TABLE
      # Not a moms account the declaration misses either.
      assert is_declaration_vat_account(account) is False
    assert is_declaration_vat_account("2641") is True
    assert is_declaration_vat_account("2644") is True

  def test_maps_reverse_charge_basis_accounts_to_the_correct_ruta(self) -> None:
    assert boxes("4515", "4516", "4517") == ["20"] * 3  # EU goods
    assert boxes("4535", "4536", "4537") == ["21"] * 3  # EU services
    assert boxes("4531", "4532", "4533") == ["22"] * 3  # Non-EU services
    assert boxes("4415", "4416", "4417") == ["23"] * 3  # Domestic goods RC
    assert boxes("4425", "4426", "4427") == ["24"] * 3  # Domestic services RC

  def test_maps_import_beskattningsunderlag_accounts_to_ruta_50(self) -> None:
    assert boxes("4545", "4546", "4547") == ["50"] * 3

  def test_maps_import_output_vat_accounts_to_ruta_60_61_62(self) -> None:
    assert boxes("2615", "2625", "2635") == ["60", "61", "62"]

  def test_maps_momspliktiga_uttag_accounts_to_ruta_06(self) -> None:
    assert boxes("3401", "3402", "3403") == ["06"] * 3

  def test_maps_rent_under_frivillig_skattskyldighet_to_ruta_08(self) -> None:
    assert ACCOUNT_TO_BOX["3913"] == "08"
    assert ACCOUNT_RUTA["3913"] == {"box": "ruta08", "side": "credit"}
    # Hyres- and Arrendeintäkter hold exempt rent too: the momskod decides.
    assert boxes("3911", "3912") == [None, None]


class TestGetBoxForAccount:
  def test_returns_the_box_for_known_accounts(self) -> None:
    assert get_box_for_account("2611") == "10"
    assert get_box_for_account("4535") == "21"

  def test_returns_none_for_unknown_accounts(self) -> None:
    assert get_box_for_account("9999") is None
    assert get_box_for_account("1930") is None  # bank account, not VAT-related


class TestBoxLabels:
  def test_carries_the_swedish_label_of_each_box(self) -> None:
    assert "Utgående moms 25%" in BOX_LABELS["10"]
    assert "inköp 25%" in BOX_LABELS["30"]
    assert "Ingående moms" in BOX_LABELS["48"]
    assert "Moms att betala" in BOX_LABELS["49"]


# ACCOUNT_RUTA, ACCOUNT_TO_BOX and the reverse-charge basis lists are derived from VAT_ACCOUNT_TABLE. Before, they were four
# hand-kept copies held together by a drift test; these are those copies as they stood (account, ruta, side), and the derived
# maps must equal them exactly. Deliberate changes since: the vilande accounts 2618/2628/2638/2648 left (crm#1562), and 3913
# joined ruta 08.
OLD_ACCOUNT_RUTA = """
  2610:10:c 2611:10:c 2612:10:c 2613:10:c 2616:10:c 2620:11:c 2621:11:c 2622:11:c 2623:11:c
  2626:11:c 2630:12:c 2631:12:c 2632:12:c 2633:12:c 2636:12:c 2614:30:c 2624:31:c
  2634:32:c 2640:48:d 2641:48:d 2642:48:d 2645:48:d 2646:48:d 2647:48:d 2649:48:d 2615:60:c
  2625:61:c 2635:62:c 3000:05:c 3001:05:c 3002:05:c 3003:05:c 3401:06:c 3402:06:c 3403:06:c 3913:08:c 3108:35:c
  3107:38:c 3308:39:c 3105:36:c 3305:40:c 3004:42:c 3100:42:c 3404:42:c 3980:42:c 3994:42:c 3231:41:c
  3232:41:c 3233:41:c 4512:37:d 4515:20:d 4516:20:d 4517:20:d 4535:21:d 4536:21:d 4537:21:d 4531:22:d
  4532:22:d 4533:22:d 4415:23:d 4416:23:d 4417:23:d 4425:24:d 4426:24:d 4427:24:d 4545:50:d 4546:50:d
  4547:50:d
"""
OLD_ACCOUNT_TO_BOX = """
  3000:05 3001:05 3002:05 3003:05 3401:06 3402:06 3403:06 3913:08 3107:38 4512:37 3108:35 3521:35 3105:36
  3522:36 3109:38 3308:39 3305:40 3231:41 3232:41 3233:41 3004:42 3100:42 3404:42 3980:42 3994:42
  2610:10 2611:10 2612:10 2613:10 2616:10 2620:11 2621:11 2622:11 2623:11 2626:11
  2630:12 2631:12 2632:12 2633:12 2636:12 2614:30 2624:31 2634:32 2615:60 2625:61 2635:62
  2640:48 2641:48 2642:48 2645:48 2646:48 2647:48 2649:48 4515:20 4516:20 4517:20 4535:21
  4536:21 4537:21 4531:22 4532:22 4533:22 4415:23 4416:23 4417:23 4425:24 4426:24 4427:24 4545:50
  4546:50 4547:50
"""


class TestVatAccountTableParityWithTheCopiesItReplaced:
  def test_account_ruta_equals_the_old_declaration_map(self) -> None:
    sides = {"c": "credit", "d": "debit"}
    expected = {account: {"box": f"ruta{box}", "side": sides[side]} for account, box, side in (row.split(":") for row in OLD_ACCOUNT_RUTA.split())}
    assert expected == ACCOUNT_RUTA
    # reports' ACCOUNT_RUTA is its owner's copy until reports.api.08 derives it; the table itself says the same.
    declared = {a: {"box": f"ruta{row['box']}", "side": row["side"]} for a, row in VAT_ACCOUNT_TABLE.items() if row.get("declared") is not False}
    assert expected == declared

  def test_account_to_box_equals_the_old_box_map_label_only_accounts_included(self) -> None:
    assert dict(row.split(":") for row in OLD_ACCOUNT_TO_BOX.split()) == ACCOUNT_TO_BOX

  def test_the_reverse_charge_basis_lists_equal_the_old_ones(self) -> None:
    assert RC_BASIS_ACCOUNTS == {
      *("4515", "4516", "4517", "4535", "4536", "4537", "4531", "4532", "4533"),
      *("4415", "4416", "4417", "4425", "4426", "4427"),
    }
    assert sorted(RC_BASIS_ACCOUNTS_BY_RATE["r25"]) == ["4415", "4425", "4515", "4531", "4535"]
    assert sorted(RC_BASIS_ACCOUNTS_BY_RATE["r12"]) == ["4416", "4426", "4516", "4532", "4536"]
    assert sorted(RC_BASIS_ACCOUNTS_BY_RATE["r6"]) == ["4417", "4427", "4517", "4533", "4537"]

  def test_the_basis_account_per_purchase_type_and_sats_equals_the_old_pickers(self) -> None:
    old: dict[VatBasisKind, list[str]] = {
      "eu_goods": ["4515", "4516", "4517"],
      "eu_services": ["4535", "4536", "4537"],
      "non_eu_services": ["4531", "4532", "4533"],
      "domestic_goods": ["4415", "4416", "4417"],
      "domestic_services": ["4425", "4426", "4427"],
      "import": ["4545", "4546", "4547"],
    }
    for kind, accounts in old.items():
      assert [vat_basis_account(kind, rate) for rate in (0.25, 0.12, 0.06)] == accounts
      assert vat_basis_account(kind, 0) is None
