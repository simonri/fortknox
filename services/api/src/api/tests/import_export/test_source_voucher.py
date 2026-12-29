"""Port of src/lib/providers/__tests__/source-voucher.test.ts. A false positive becomes a wrong verifikat link on a migrated
invoice, so garbage comes out as None, never as a best-effort number."""

from typing import Any

import pytest
from api.migration_providers.source_voucher import parse_source_voucher_ref, source_voucher_from_parts


@pytest.mark.parametrize(
  ("value", "expected"),
  [
    ("A329", ("A", 329)),
    ("A 329", ("A", 329)),
    ("a-329", ("A", 329)),
    ("  B12 ", ("B", 12)),
    ("329", (None, 329)),
    (329, (None, 329)),
  ],
)
def test_reads_a_reference(value: Any, expected: tuple[str | None, int]) -> None:
  assert parse_source_voucher_ref(value) == {"series": expected[0], "number": expected[1]}


@pytest.mark.parametrize("value", [None, "", "   ", "A", "A329B", "12.5", "0", "-5", "Verifikation A329", 3.5, True, {"VoucherNumber": "A1"}], ids=repr)
def test_reads_nothing_it_is_not_certain_of(value: Any) -> None:
  assert parse_source_voucher_ref(value) is None


@pytest.mark.parametrize(
  ("series", "number", "expected"),
  [("A", 329, ("A", 329)), ("a", "329", ("A", 329)), (None, 7, (None, 7)), ("", 7, (None, 7))],
)
def test_reads_fortnoxs_split_form_with_or_without_a_series(series: Any, number: Any, expected: tuple[str | None, int]) -> None:
  assert source_voucher_from_parts(series, number) == {"series": expected[0], "number": expected[1]}


@pytest.mark.parametrize("number", [0, None, "x", 1.5], ids=repr)
def test_needs_a_number(number: Any) -> None:
  assert source_voucher_from_parts("A", number) is None
