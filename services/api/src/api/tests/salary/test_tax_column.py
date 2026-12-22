"""Port of src/lib/salary/__tests__/tax-column.test.ts (10 cases): the tax column a salaried employee's birth year
decides, and the six named Skatteverket columns."""

from api.salary.tax_column import derive_tax_column, get_tax_column_option, tax_column_options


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

  def test_the_age_limit_is_67_from_income_year_2027(self) -> None:
    # Skatteverket 2027: column 1 is "inte fyllt 67 (född 1960 eller senare)".
    assert derive_tax_column("196006151234", 2027) == 1
    assert derive_tax_column("195906151234", 2027) is None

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
    assert [o["value"] for o in tax_column_options(2026)] == [1, 2, 3, 4, 5, 6]

  def test_looks_up_an_option_by_value(self) -> None:
    one = get_tax_column_option(1, 2026)
    three = get_tax_column_option(3, 2026)
    assert one is not None and "under 66" in one["label"]
    assert three is not None and "66+" in three["label"]
    assert get_tax_column_option(99, 2026) is None

  def test_names_the_2027_age_limit(self) -> None:
    labels = " ".join(o["label"] + o["description"] for o in tax_column_options(2027))
    assert "67" in labels and "66" not in labels
    six = get_tax_column_option(6, 2027)
    assert six is not None and six["description"] == "Född 1960 eller senare"
