"""`api.money` against Node: 100k recorded values each (fixtures from docs/port/tools/parity/record_money.py)."""

from api.money import js_round2, round_ore


def test_js_round2_matches_math_round_idiom(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/js_round2.expected.json.gz")
  assert len(fixture.cases) == 100_000
  assert_parity(js_round2, fixture)


def test_round_ore_matches_money_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/round_ore.expected.json.gz")
  assert len(fixture.cases) == 100_000
  assert_parity(round_ore, fixture)
