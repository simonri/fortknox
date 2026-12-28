"""Port of src/lib/reports/__tests__/class-8-groups.test.ts."""

import pytest
from api.reports.class_8_groups import CLASS_8_GROUPS, class8_group_of, split_class8


class TestClass8GroupOf:
  @pytest.mark.parametrize(
    ("key", "accounts"),
    [
      ("finansiella_poster", ["8010", "8113", "8250", "8314", "8423"]),
      ("bokslutsdispositioner", ["8811", "8850"]),
      ("skatter", ["8910", "8980"]),
      # Årets resultat sits in kontogrupp 89 but is no tax: a block of its own.
      ("arets_resultat", ["8990", "8999"]),
    ],
  )
  def test_puts_each_kontogrupp_in_its_block(self, key: str, accounts: list[str]) -> None:
    assert [class8_group_of(account).key for account in accounts] == [key] * len(accounts)

  def test_keeps_a_kontogrupp_bas_leaves_unused_in_a_block_of_its_own_above_the_line(self) -> None:
    group = class8_group_of("8510")
    assert (group.key, group.above_result_after_financial) == ("ovriga_finansiella_poster", True)

  def test_puts_every_block_above_resultat_efter_finansiella_poster_first(self) -> None:
    assert [(group.heading, group.above_result_after_financial) for group in CLASS_8_GROUPS] == [
      ("Finansiella poster", True),
      ("Övriga finansiella poster", True),
      ("Bokslutsdispositioner", False),
      ("Skatter", False),
      ("Årets resultat", False),
    ]


class TestSplitClass8:
  def test_returns_the_blocks_in_order_with_each_item_in_its_block_and_leaves_empty_ones_out(self) -> None:
    rows = [{"account_number": account} for account in ("8910", "8423", "8811", "8314")]
    blocks = split_class8(rows, lambda row: row["account_number"])
    assert [(group.key, [row["account_number"] for row in items]) for group, items in blocks] == [
      ("finansiella_poster", ["8423", "8314"]),
      ("bokslutsdispositioner", ["8811"]),
      ("skatter", ["8910"]),
    ]

  def test_returns_nothing_for_no_items(self) -> None:
    assert split_class8([], lambda row: row["account_number"]) == []
