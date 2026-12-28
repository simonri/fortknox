"""Port of src/lib/import/__tests__/opening-balance-defaults.test.ts (7 cases)."""

import string
from uuid import UUID

import pytest
from api.sie.opening_balance_defaults import (
  DEFAULT_OPENING_BALANCE_SERIES,
  default_import_opening_balances_on,
  default_opening_balance_series,
  standing_opening_balance_voucher_count,
)


class TestDefaultOpeningBalanceSeries:
  @pytest.mark.parametrize(
    ("in_file", "series"),
    [
      ([], "M"),
      (["A", "B", "F"], "M"),
      # A series the file uses is avoided, however it is written.
      (["A", "M"], "O"),
      (["m", " o "], "P"),
      (string.ascii_uppercase, "M"),
    ],
  )
  def test_picks_the_first_series_the_file_does_not_use(self, in_file: list[str], series: str) -> None:
    assert default_opening_balance_series(in_file) == series
    assert DEFAULT_OPENING_BALANCE_SERIES == "M"


class TestDefaultImportOpeningBalancesOn:
  @pytest.mark.parametrize(("in_file", "existing", "on"), [(True, 0, True), (True, 1, False), (False, 0, False)])
  def test_is_on_only_for_a_first_import_with_balances_in_the_file(self, *, in_file: bool, existing: int, on: bool) -> None:
    assert default_import_opening_balances_on(has_opening_balances=in_file, existing_ib_entry_count=existing) is on


class TestReplacingAnEarlierImport:
  REPLACED = UUID("550e8400-e29b-41d4-a716-446655440000")

  @pytest.mark.parametrize(
    ("others", "replacing", "standing"),
    [
      # The replace stornoes the replaced import's voucher before it books.
      ([], REPLACED, 0),
      ([], str(REPLACED), 0),
      # Added to the import instead of replacing it.
      ([], None, 1),
      # Booked by hand, or by another import.
      ([None], REPLACED, 1),
      (["another-import"], REPLACED, 1),
    ],
  )
  def test_counts_the_vouchers_that_still_stand(self, others: list[object], replacing: object, standing: int) -> None:
    vouchers = [{"import_batch_id": batch} for batch in (self.REPLACED, *others)]
    count = standing_opening_balance_voucher_count(vouchers, replacing)  # type: ignore[arg-type]
    assert count == standing
    assert default_import_opening_balances_on(has_opening_balances=True, existing_ib_entry_count=count) is (standing == 0)
