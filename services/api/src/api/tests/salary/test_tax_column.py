"""Port of src/lib/salary/__tests__/tax-column.test.ts (10 cases): the tax column a salaried employee's birth year
decides, and the six named Skatteverket columns."""

from api.salary.tax_column import TAX_COLUMN_OPTIONS, derive_tax_column, get_tax_column_option


class TestDeriveTaxColumn:
  def test_returns_column_1_for_an_employee_comfortably_under_66(self) -> None:
    # Born 1990: 36 in 2026.
    assert derive_tax_column("199003151234", 2026) == 1

  def test_returns_column_1_at_the_exact_under_66_boundary_born_1960_for_2026(self) -> None:
    # "född 1960 eller senare" = kolumn 1 för inkomståret 2026
    assert derive_tax_column("196006151234", 2026) == 1

  def test_returns_null_manual_for_the_66_plus_group_born_1959_for_2026(self) -> None:
    # Column 2 (pension) vs 3 (working senior) can't be inferred from age.
    assert derive_tax_column("195906151234", 2026) is None

  def test_returns_null_for_a_clearly_senior_employee(self) -> None:
    assert derive_tax_column("194001011234", 2026) is None

  def test_tracks_the_boundary_with_the_income_year(self) -> None:
    # Born 1959: under-66 group for 2025 (year - 66 = 1959), 66+ group for 2026.
    assert derive_tax_column("195906151234", 2025) == 1
    assert derive_tax_column("195906151234", 2026) is None

  def test_works_from_a_masked_personnummer(self) -> None:
    assert derive_tax_column("19900315-XXXX", 2026) == 1

  def test_returns_null_when_there_is_not_enough_of_a_birthdate_to_decide(self) -> None:
    assert derive_tax_column("", 2026) is None
    assert derive_tax_column("1990", 2026) is None
    assert derive_tax_column("199003", 2026) is None

  def test_returns_null_for_an_implausible_birth_year(self) -> None:
    assert derive_tax_column("180003151234", 2026) is None
    # birth year after the income year
    assert derive_tax_column("203003151234", 2026) is None


class TestTaxColumnOptions:
  def test_covers_all_six_skatteverket_columns_in_order(self) -> None:
    assert [o["value"] for o in TAX_COLUMN_OPTIONS] == [1, 2, 3, 4, 5, 6]

  def test_looks_up_an_option_by_value(self) -> None:
    one = get_tax_column_option(1)
    three = get_tax_column_option(3)
    assert one is not None and "under 66" in one["label"]
    assert three is not None and "66+" in three["label"]
    assert get_tax_column_option(99) is None
