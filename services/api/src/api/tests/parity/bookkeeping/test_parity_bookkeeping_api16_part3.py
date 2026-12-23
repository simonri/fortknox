"""bookkeeping.api.16 part 3 against Node (docs/port/tools/parity/record_bookkeeping_api16_part3.py): correction-shape.ts
negatesOriginal over seeded pairs of verifikat, and the source type lists of correction-paths.ts and
date-fixed-source-types.ts that the correction doors refuse by."""

from typing import Any

from api.bookkeeping.correction_shape import negates_original
from api.bookkeeping.journal_entry_corrections import LINE_RATTELSE_EXCLUDED_SOURCES
from api.bookkeeping.storno_target import DATE_FIXED_SOURCE_TYPES


def test_negates_original_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(negates_original, parity_fixture("bookkeeping/api16_negates_original.expected.json.gz"))


def test_the_correction_source_type_lists_match_ts(parity_fixture, assert_parity) -> None:
  def port() -> dict[str, Any]:
    return {"lineExcluded": list(LINE_RATTELSE_EXCLUDED_SOURCES), "dateFixed": list(DATE_FIXED_SOURCE_TYPES)}

  assert_parity(port, parity_fixture("bookkeeping/api16_correction_source_lists.expected.json.gz"))
