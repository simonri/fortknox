"""Port of src/lib/documents/__tests__/voucher-ref-resolver.test.ts (22 cases): the pure index and resolution."""

from typing import Any

from api.documents.voucher_ref_resolver import (
  DatedSourceVoucherRef,
  FiscalPeriodRow,
  VoucherRow,
  build_copy_indexes,
  build_voucher_index,
  candidates_for_number,
  candidates_for_ref,
  is_live_copy,
  period_id_for_date,
  resolve_dated_ref,
  resolve_live_dated_ref,
  source_voucher_label,
  voucher_label,
)

PERIOD_2024 = "period-2024"
PERIOD_2025 = "period-2025"

PERIODS: list[FiscalPeriodRow] = [
  {"id": PERIOD_2024, "period_start": "2024-01-01", "period_end": "2024-12-31", "is_closed": False, "locked_at": None},
  {"id": PERIOD_2025, "period_start": "2025-01-01", "period_end": "2025-12-31", "is_closed": False, "locked_at": None},
]


def make_voucher(entry_id: str, **overrides: Any) -> VoucherRow:
  return {  # type: ignore[return-value]
    "id": entry_id,
    "fiscal_period_id": PERIOD_2024,
    "entry_date": "2024-03-14",
    "description": "Import: A31",
    "voucher_series": "A",
    "voucher_number": 47,
    "source_voucher_series": "A",
    "source_voucher_number": 31,
    **overrides,
  }


class TestBuildVoucherIndex:
  def test_indexes_an_entry_by_both_its_period_key_and_its_source_ref(self) -> None:
    index = build_voucher_index([make_voucher("je-1")])
    assert index.by_period_key.get(f"{PERIOD_2024}|A|31") == "je-1"
    assert len(candidates_for_ref(index, {"series": "A", "number": 31})) == 1
    assert len(index.ambiguous_period_keys) == 0

  def test_skips_entries_with_no_source_ref(self) -> None:
    index = build_voucher_index([make_voucher("je-1", source_voucher_series=None, source_voucher_number=None)])
    assert (len(index.by_period_key), len(index.by_source_ref), len(index.by_number)) == (0, 0, 0)

  def test_drops_both_entries_when_one_source_ref_repeats_inside_a_fiscal_year(self) -> None:
    index = build_voucher_index([make_voucher("je-1"), make_voucher("je-2")])
    assert f"{PERIOD_2024}|A|31" not in index.by_period_key
    assert f"{PERIOD_2024}|A|31" in index.ambiguous_period_keys
    # Both stay discoverable so a caller can present the choice.
    assert len(candidates_for_ref(index, {"series": "A", "number": 31})) == 2

  def test_keeps_a_third_repeat_out_of_by_period_key_once_the_key_is_ambiguous(self) -> None:
    index = build_voucher_index([make_voucher("je-1"), make_voucher("je-2"), make_voucher("je-3")])
    assert f"{PERIOD_2024}|A|31" not in index.by_period_key
    assert len(candidates_for_ref(index, {"series": "A", "number": 31})) == 3

  def test_keeps_the_same_source_ref_in_different_fiscal_years_apart(self) -> None:
    index = build_voucher_index([make_voucher("je-2024"), make_voucher("je-2025", fiscal_period_id=PERIOD_2025, entry_date="2025-03-14")])
    assert index.by_period_key.get(f"{PERIOD_2024}|A|31") == "je-2024"
    assert index.by_period_key.get(f"{PERIOD_2025}|A|31") == "je-2025"
    assert len(candidates_for_ref(index, {"series": "A", "number": 31})) == 2

  def test_matches_series_case_insensitively_on_both_sides(self) -> None:
    index = build_voucher_index([make_voucher("je-1", source_voucher_series="a")])
    assert len(candidates_for_ref(index, {"series": "A", "number": 31})) == 1
    assert index.by_period_key.get(f"{PERIOD_2024}|A|31") == "je-1"


class TestCandidatesForNumber:
  def test_finds_a_number_across_every_series(self) -> None:
    index = build_voucher_index([make_voucher("je-a", source_voucher_series="A"), make_voucher("je-b", source_voucher_series="B")])
    assert [v["id"] for v in candidates_for_number(index, 31)] == ["je-a", "je-b"]
    assert candidates_for_number(index, 999) == []


class TestPeriodIdForDate:
  def test_finds_the_period_containing_the_date_inclusive_of_both_bounds(self) -> None:
    assert period_id_for_date(PERIODS, "2024-01-01") == PERIOD_2024
    assert period_id_for_date(PERIODS, "2024-12-31") == PERIOD_2024
    assert period_id_for_date(PERIODS, "2025-06-01") == PERIOD_2025
    assert period_id_for_date(PERIODS, "2023-06-01") is None


INDEX = build_voucher_index([make_voucher("je-2024"), make_voucher("je-2025", fiscal_period_id=PERIOD_2025, entry_date="2025-03-14")])


class TestResolveDatedRef:
  def test_resolves_via_the_fiscal_period_the_attachment_date_falls_in(self) -> None:
    assert resolve_dated_ref(INDEX, PERIODS, {"series": "A", "number": 31, "date": "2024-05-02"}) == "je-2024"
    assert resolve_dated_ref(INDEX, PERIODS, {"series": "A", "number": 31, "date": "2025-05-02"}) == "je-2025"

  def test_returns_none_when_the_date_falls_outside_every_known_period(self) -> None:
    assert resolve_dated_ref(INDEX, PERIODS, {"series": "A", "number": 31, "date": "2023-05-02"}) is None

  def test_resolves_a_financial_year_window_when_exactly_one_entry_falls_inside_it(self) -> None:
    assert resolve_dated_ref(INDEX, PERIODS, {"series": "A", "number": 31, "date": "2024-01-01", "dateTo": "2024-12-31"}) == "je-2024"

  def test_refuses_a_financial_year_window_that_spans_two_candidates(self) -> None:
    assert resolve_dated_ref(INDEX, PERIODS, {"series": "A", "number": 31, "date": "2024-01-01", "dateTo": "2025-12-31"}) is None

  def test_returns_none_for_an_ambiguous_key_rather_than_picking_one(self) -> None:
    ambiguous = build_voucher_index([make_voucher("je-1"), make_voucher("je-2")])
    assert resolve_dated_ref(ambiguous, PERIODS, {"series": "A", "number": 31, "date": "2024-05-02"}) is None


class TestResolveLiveDatedRef:
  """An SIE re-sync leaves a reversed copy beside the live one."""

  LIVE = make_voucher("je-live", status="posted")
  FIRST_COPY = make_voucher("je-first-copy", status="reversed")
  YEAR_2024: DatedSourceVoucherRef = {"series": "A", "number": 31, "date": "2024-01-01", "dateTo": "2024-12-31"}
  DAY_2024: DatedSourceVoucherRef = {"series": "A", "number": 31, "date": "2024-03-14"}

  def test_treats_only_a_reversed_entry_as_a_copy_that_is_not_live(self) -> None:
    assert is_live_copy(self.LIVE) is True
    assert is_live_copy(self.FIRST_COPY) is False
    # A row without a status stays a candidate, as the fetchers never leave one.
    assert is_live_copy(make_voucher("je-unknown")) is True

  def test_indexes_the_live_and_the_reversed_copies_apart(self) -> None:
    copies = build_copy_indexes([self.LIVE, self.FIRST_COPY])
    assert [v["id"] for v in candidates_for_ref(copies.live, {"series": "A", "number": 31})] == ["je-live"]
    assert [v["id"] for v in candidates_for_ref(copies.reversed, {"series": "A", "number": 31})] == ["je-first-copy"]

  def test_resolves_to_the_live_copy_in_a_financial_year_window_and_in_a_dated_period(self) -> None:
    copies = build_copy_indexes([self.FIRST_COPY, self.LIVE])
    assert resolve_live_dated_ref(copies, PERIODS, self.YEAR_2024) == {"resolved": True, "entryId": "je-live"}
    assert resolve_live_dated_ref(copies, PERIODS, self.DAY_2024) == {"resolved": True, "entryId": "je-live"}

  def test_never_resolves_to_a_reversed_copy_even_when_it_is_the_only_candidate(self) -> None:
    copies = build_copy_indexes([self.FIRST_COPY])
    assert resolve_live_dated_ref(copies, PERIODS, self.YEAR_2024) == {"resolved": False, "reason": "only_reversed"}
    assert resolve_live_dated_ref(copies, PERIODS, self.DAY_2024) == {"resolved": False, "reason": "only_reversed"}

  def test_refuses_two_live_copies_whatever_reversed_ones_sit_beside_them(self) -> None:
    copies = build_copy_indexes([self.LIVE, self.FIRST_COPY, make_voucher("je-live-2", status="posted")])
    assert resolve_live_dated_ref(copies, PERIODS, self.YEAR_2024) == {"resolved": False, "reason": "several_posted"}
    assert resolve_live_dated_ref(copies, PERIODS, self.DAY_2024) == {"resolved": False, "reason": "several_posted"}

  def test_names_a_ref_no_copy_carries_in_that_year_and_a_date_no_fiscal_period_covers(self) -> None:
    copies = build_copy_indexes([self.LIVE, self.FIRST_COPY])
    year_2025: DatedSourceVoucherRef = {**self.YEAR_2024, "date": "2025-01-01", "dateTo": "2025-12-31"}
    assert resolve_live_dated_ref(copies, PERIODS, year_2025) == {"resolved": False, "reason": "no_verifikat"}
    assert resolve_live_dated_ref(copies, PERIODS, {**self.DAY_2024, "date": "2025-03-14"}) == {"resolved": False, "reason": "no_verifikat"}
    assert resolve_live_dated_ref(copies, PERIODS, {**self.DAY_2024, "date": "2023-03-14"}) == {"resolved": False, "reason": "no_fiscal_year"}

  def test_keeps_each_year_apart_a_reversed_copy_in_one_year_does_not_affect_the_live_one_in_the_next(self) -> None:
    copies = build_copy_indexes([self.FIRST_COPY, make_voucher("je-2025", status="posted", fiscal_period_id=PERIOD_2025, entry_date="2025-03-14")])
    assert resolve_live_dated_ref(copies, PERIODS, self.YEAR_2024) == {"resolved": False, "reason": "only_reversed"}
    year_2025: DatedSourceVoucherRef = {**self.YEAR_2024, "date": "2025-01-01", "dateTo": "2025-12-31"}
    assert resolve_live_dated_ref(copies, PERIODS, year_2025) == {"resolved": True, "entryId": "je-2025"}


class TestLabels:
  def test_separates_our_voucher_label_from_the_source_label(self) -> None:
    entry = make_voucher("je-1")
    assert voucher_label(dict(entry)) == "A47"
    assert source_voucher_label(dict(entry)) == "A31"

  def test_returns_none_when_a_label_is_not_fully_populated(self) -> None:
    assert voucher_label({"voucher_series": "A", "voucher_number": None}) is None
    assert source_voucher_label({"source_voucher_series": None, "source_voucher_number": 31}) is None
