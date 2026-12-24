"""Port of the amountToOre and buildStableExternalIds cases of src/lib/transactions/__tests__/external-id.test.ts (10 of
its 65 cases; the two functions are ported early by banking.api.05 for the Enable Banking sync, the rest of the file
stays with banking.api.08). amountToOre runs in doubles as the TS did; the last cases pin the JS rounding edges the
stored dedup key depends on (1.005 * 100 is 100.49999999999999, so 100; -0 prints as "0")."""

from decimal import Decimal

from api.transactions.external_id import amount_to_ore, build_stable_external_ids


class TestAmountToOre:
  def test_normalizes_a_js_number_to_integer_ore(self) -> None:
    assert amount_to_ore(1234.5) == 123450
    assert amount_to_ore(-250) == -25000
    assert amount_to_ore(0) == 0

  def test_normalizes_a_numeric_string_postgrest_representation_to_the_same_ore(self) -> None:
    assert amount_to_ore("1234.50") == 123450
    assert amount_to_ore("1234.5") == amount_to_ore(1234.5)
    assert amount_to_ore("-250.00") == amount_to_ore(-250)
    assert amount_to_ore("100") == 10000

  def test_rounds_sub_ore_noise_deterministically_never_to_fixed(self) -> None:
    assert amount_to_ore(0.1 + 0.2) == 30
    assert amount_to_ore(19.995) == 2000


class TestBuildStableExternalIds:
  def test_derives_the_id_from_account_date_ore_not_from_any_bank_id(self) -> None:
    assert build_stable_external_ids("eb", "SE123", [{"date": "2024-06-15", "amount": -500}]) == ["eb_SE123_2024-06-15_-50000_0"]

  def test_disambiguates_genuinely_identical_transactions_with_an_occurrence_index(self) -> None:
    ids = build_stable_external_ids("eb", "acc", [{"date": "2024-06-15", "amount": -250}] * 3)
    assert ids == ["eb_acc_2024-06-15_-25000_0", "eb_acc_2024-06-15_-25000_1", "eb_acc_2024-06-15_-25000_2"]

  def test_produces_the_same_set_of_ids_regardless_of_provider_ordering(self) -> None:
    a = build_stable_external_ids(
      "eb", "acc", [{"date": "2024-06-15", "amount": -250}, {"date": "2024-06-16", "amount": -100}, {"date": "2024-06-15", "amount": -250}]
    )
    b = build_stable_external_ids(
      "eb", "acc", [{"date": "2024-06-15", "amount": -250}, {"date": "2024-06-15", "amount": -250}, {"date": "2024-06-16", "amount": -100}]
    )
    assert set(a) == set(b)

  def test_treats_string_and_number_amounts_as_the_same_id(self) -> None:
    num = build_stable_external_ids("eb", "acc", [{"date": "2024-06-15", "amount": 1234.5}])
    string = build_stable_external_ids("eb", "acc", [{"date": "2024-06-15", "amount": "1234.50"}])
    assert num == string

  def test_keeps_distinct_amounts_and_dates_on_separate_occurrence_counters(self) -> None:
    ids = build_stable_external_ids(
      "eb",
      "acc",
      [
        {"date": "2024-06-15", "amount": -250},
        {"date": "2024-06-15", "amount": -100},
        {"date": "2024-06-16", "amount": -250},
        {"date": "2024-06-15", "amount": -250},
      ],
    )
    assert ids == ["eb_acc_2024-06-15_-25000_0", "eb_acc_2024-06-15_-10000_0", "eb_acc_2024-06-16_-25000_0", "eb_acc_2024-06-15_-25000_1"]

  def test_returns_an_empty_array_for_an_empty_batch(self) -> None:
    assert build_stable_external_ids("eb", "acc", []) == []

  def test_format_is_frozen(self) -> None:
    # FORMAT-FREEZE guard: external_id is a STORED key; changing the template orphans every prior row.
    assert build_stable_external_ids("eb", "SE0000000000000000000000", [{"date": "2026-04-07", "amount": -11231}]) == [
      "eb_SE0000000000000000000000_2026-04-07_-1123100_0"
    ]


class TestJsRoundingEdges:
  """Not in the TS suite: the double arithmetic of Math.round(Number(x) * 100), which a Decimal port would change."""

  def test_half_ore_products_round_as_the_double_does(self) -> None:
    assert amount_to_ore(1.005) == 100  # 100.49999999999999
    assert amount_to_ore(2.675) == 268  # 267.5 exactly: half rounds up
    assert amount_to_ore(-0.005) == 0  # Math.round(-0.5) is -0
    assert amount_to_ore(Decimal("1.005")) == 100  # a converted bank row's Decimal holds the JS number's digits

  def test_negative_zero_prints_as_zero(self) -> None:
    assert build_stable_external_ids("eb", "acc", [{"date": "2024-01-01", "amount": -0.004}]) == ["eb_acc_2024-01-01_0_0"]
