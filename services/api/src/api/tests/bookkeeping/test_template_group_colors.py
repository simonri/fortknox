"""lib/bookkeeping/__tests__/template-group-colors.test.ts (ported early by bookkeeping.api.07 with its subject)."""

import re

from api.bookkeeping.template_group_colors import HUE_DOT_CLASS, account_hue, template_group_hue


def test_gives_every_family_a_hue_and_unknown_groups_the_neutral_one() -> None:
  assert template_group_hue("revenue") == "green"
  assert template_group_hue("it_software") == "blue"
  assert template_group_hue("representation") == "rose"
  assert template_group_hue(None) == "slate"


def test_falls_back_to_the_account_class_for_bare_account_numbers() -> None:
  assert account_hue("3041") == "green"
  assert account_hue("5420") == "blue"
  assert account_hue("6071") == "rose"
  assert account_hue("1930") == "slate"
  assert account_hue(None) == "slate"


def test_has_a_dot_class_for_every_hue() -> None:
  for hue in ("green", "blue", "amber", "rose", "violet", "teal", "slate"):
    assert re.match(r"bg-", HUE_DOT_CLASS[hue])
