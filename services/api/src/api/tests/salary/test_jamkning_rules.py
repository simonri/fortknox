"""Port of src/lib/salary/__tests__/jamkning-rules.test.ts (16 cases): the jämkning beslut rules, the sparse-patch
check and the CHECK constraint backstop (#2058, #2256)."""

from api.salary.jamkning_rules import (
  JAMKNING_CHECK_CONSTRAINT,
  JAMKNING_END_REQUIRED,
  JAMKNING_ORDER,
  JAMKNING_ROW_INCOMPLETE,
  JAMKNING_START_REQUIRED,
  JamkningIssue,
  jamkning_issue_from_db_error,
  touches_jamkning,
  validate_jamkning,
)


class TestValidateJamkning:
  def test_accepts_a_complete_beslut(self) -> None:
    assert validate_jamkning({"jamkning_percentage": 15, "jamkning_valid_from": "2026-01-01", "jamkning_valid_to": "2026-12-31"}) == []

  def test_accepts_no_beslut_at_all_with_or_without_stray_dates(self) -> None:
    assert validate_jamkning({}) == []
    assert validate_jamkning({"jamkning_percentage": None, "jamkning_valid_from": None, "jamkning_valid_to": None}) == []
    assert validate_jamkning({"jamkning_percentage": None, "jamkning_valid_from": "2026-01-01", "jamkning_valid_to": None}) == []

  def test_requires_the_start_date_when_a_percentage_is_set(self) -> None:
    issues = validate_jamkning({"jamkning_percentage": 15, "jamkning_valid_from": None, "jamkning_valid_to": "2026-12-31"})
    assert issues == [JamkningIssue("jamkning_valid_from", JAMKNING_START_REQUIRED)]

  def test_requires_the_end_date_when_a_percentage_is_set(self) -> None:
    # #2058: the engine never applies a beslut without it.
    issues = validate_jamkning({"jamkning_percentage": 15, "jamkning_valid_from": "2026-01-01", "jamkning_valid_to": None})
    assert issues == [JamkningIssue("jamkning_valid_to", JAMKNING_END_REQUIRED)]

  def test_treats_an_undefined_end_date_like_a_null_one(self) -> None:
    issues = validate_jamkning({"jamkning_percentage": 15, "jamkning_valid_from": "2026-01-01"})
    assert [i.field for i in issues] == ["jamkning_valid_to"]

  def test_treats_0_percent_as_a_beslut(self) -> None:
    # Skatteverket can decide on zero withholding.
    issues = validate_jamkning({"jamkning_percentage": 0, "jamkning_valid_from": None, "jamkning_valid_to": None})
    assert [i.field for i in issues] == ["jamkning_valid_from", "jamkning_valid_to"]

  def test_reports_both_missing_dates_in_field_order(self) -> None:
    assert validate_jamkning({"jamkning_percentage": 15}) == [
      JamkningIssue("jamkning_valid_from", JAMKNING_START_REQUIRED),
      JamkningIssue("jamkning_valid_to", JAMKNING_END_REQUIRED),
    ]

  def test_rejects_an_end_date_before_the_start_date(self) -> None:
    issues = validate_jamkning({"jamkning_percentage": 15, "jamkning_valid_from": "2026-06-01", "jamkning_valid_to": "2026-01-31"})
    assert issues == [JamkningIssue("jamkning_valid_to", JAMKNING_ORDER)]

  def test_checks_date_ordering_even_without_a_percentage(self) -> None:
    # The schema's body-only use.
    issues = validate_jamkning({"jamkning_percentage": None, "jamkning_valid_from": "2026-06-01", "jamkning_valid_to": "2026-01-31"})
    assert issues == [JamkningIssue("jamkning_valid_to", JAMKNING_ORDER)]

  def test_accepts_a_one_day_window(self) -> None:
    assert validate_jamkning({"jamkning_percentage": 15, "jamkning_valid_from": "2026-03-01", "jamkning_valid_to": "2026-03-01"}) == []


class TestTouchesJamkning:
  def test_is_true_for_any_jamkning_key_including_an_explicit_null(self) -> None:
    assert touches_jamkning({"jamkning_percentage": 15}) is True
    assert touches_jamkning({"jamkning_valid_from": None}) is True
    assert touches_jamkning({"jamkning_valid_to": "2026-12-31"}) is True

  def test_is_false_for_an_unrelated_patch_so_legacy_rows_stay_editable(self) -> None:
    assert touches_jamkning({"first_name": "Ny", "monthly_salary": 38000}) is False
    assert touches_jamkning({}) is False


# The PostgREST error for a violated CHECK constraint, as observed against a real PostgREST: the constraint name is in
# `message` only, and `details` carries the failing row, which no caller may echo.
CHECK_ERROR = {
  "code": "23514",
  "details": "Failing row contains (...).",
  "hint": None,
  "message": f'new row for relation "employees" violates check constraint "{JAMKNING_CHECK_CONSTRAINT}"',
}


class TestJamkningIssueFromDbError:
  """#2256: the CHECK constraint backstop."""

  def test_recovers_the_validator_sentence_from_the_merged_row(self) -> None:
    # A legacy incomplete row on its next edit.
    assert jamkning_issue_from_db_error(
      CHECK_ERROR, {"jamkning_percentage": 15, "jamkning_valid_from": "2026-01-01", "jamkning_valid_to": None}
    ) == JamkningIssue("jamkning_valid_to", JAMKNING_END_REQUIRED)
    assert jamkning_issue_from_db_error(CHECK_ERROR, {"jamkning_percentage": 15, "jamkning_valid_from": None, "jamkning_valid_to": None}) == JamkningIssue(
      "jamkning_valid_from", JAMKNING_START_REQUIRED
    )
    assert jamkning_issue_from_db_error(
      CHECK_ERROR, {"jamkning_percentage": 15, "jamkning_valid_from": "2026-06-01", "jamkning_valid_to": "2026-01-31"}
    ) == JamkningIssue("jamkning_valid_to", JAMKNING_ORDER)

  def test_falls_back_to_the_umbrella_sentence_when_the_merged_row_is_valid(self) -> None:
    # A concurrent change.
    assert jamkning_issue_from_db_error(
      CHECK_ERROR, {"jamkning_percentage": 15, "jamkning_valid_from": "2026-01-01", "jamkning_valid_to": "2026-12-31"}
    ) == JamkningIssue("jamkning_valid_to", JAMKNING_ROW_INCOMPLETE)
    assert jamkning_issue_from_db_error(CHECK_ERROR) == JamkningIssue("jamkning_valid_to", JAMKNING_ROW_INCOMPLETE)

  def test_accepts_the_node_postgres_shape_which_names_the_constraint_in_its_own_field(self) -> None:
    assert jamkning_issue_from_db_error({"code": "23514", "message": "anything", "constraint": JAMKNING_CHECK_CONSTRAINT}) == JamkningIssue(
      "jamkning_valid_to", JAMKNING_ROW_INCOMPLETE
    )

  def test_ignores_every_other_error(self) -> None:
    assert jamkning_issue_from_db_error(None) is None
    assert jamkning_issue_from_db_error(CHECK_ERROR["message"]) is None
    # Another CHECK constraint on the same table.
    assert (
      jamkning_issue_from_db_error({"code": "23514", "message": 'new row for relation "employees" violates check constraint "employees_tax_column_check"'})
      is None
    )
    # The constraint name under a different SQLSTATE is not the constraint.
    assert jamkning_issue_from_db_error({"code": "P0001", "message": CHECK_ERROR["message"]}) is None
    assert jamkning_issue_from_db_error({"code": "23514"}) is None
