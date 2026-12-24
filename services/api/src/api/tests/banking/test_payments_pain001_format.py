"""Port of src/lib/payments/__tests__/pain001-format.test.ts (3 cases): the value rules both pain.001 files share."""

from api.transactions.payments.pain001_format import format_pain_amount, max35, pain_control_sum, suffix_id


class TestPain001Format:
  def test_renders_an_amount_to_ore_with_a_dot_separator(self) -> None:
    assert format_pain_amount(25500) == "25500.00"
    assert format_pain_amount(1234.565) == "1234.57"
    assert format_pain_amount(0.1 + 0.2) == "0.30"

  def test_sums_the_amounts_as_rendered(self) -> None:
    # Three amounts that each round up: summing raw and rounding once gives 30.02; the bank adds the rendered 10.01 three times.
    amounts = [10.005, 10.005, 10.005]
    assert [format_pain_amount(a) for a in amounts] == ["10.01", "10.01", "10.01"]
    assert format_pain_amount(pain_control_sum(amounts)) == "30.03"

  def test_keeps_ids_within_max35text_and_the_suffix_intact(self) -> None:
    assert len(max35("x" * 40)) == 35
    suffixed = suffix_id("L" * 40, "-TX0001")
    assert len(suffixed) == 35
    assert suffixed.endswith("-TX0001")
