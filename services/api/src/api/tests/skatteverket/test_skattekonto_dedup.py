"""Port of src/lib/skatteverket/__tests__/skattekonto-dedup.test.ts; its amounts over every number form are in
parity/skatteverket/test_parity_skatteverket.py."""

from decimal import Decimal
from typing import Any

from api.skatteverket.skattekonto_dedup import FilePartition, assign_file_dedup_keys, compute_dedup_key, content_signature, partition_file_rows

DAY = "2026-07-13"
TEXT = "Arbetsgivaravgift juni 2026"
FIRST_KEY = "h:7914fe867adca79f75ef43f276d45dfc22ac622a676a3a6e9ac163104ea3465b"
SECOND_KEY = "h:e464c2f7f8d9c4534e7c0dd140036eb9282a35c061e3346649723bcf9096f1d3"

ROW = {"transaktionsdatum": DAY, "transaktionstext": TEXT, "belopp": -15710}
BOOKED = {
  "id": "row-booked",
  "dedup_key": "id:123456789",
  "status": "booked",
  "transaktionsdatum": DAY,
  "transaktionstext": TEXT,
  "belopp_skatteverket": Decimal("-15710.00"),
}
UPCOMING = {**BOOKED, "id": "row-upcoming", "dedup_key": FIRST_KEY, "status": "upcoming"}


class TestComputeDedupKey:
  def test_uses_transaktionsidentitet_when_present(self) -> None:
    tx = {"transaktionsidentitet": 123456789, "transaktionsdatum": DAY, "beloppSkatteverket": -15710, "transaktionstext": TEXT}
    assert compute_dedup_key(tx) == "id:123456789"

  def test_the_exact_historical_hash_of_a_row_without_one(self) -> None:
    """A stored contract: if this fails, every company's rows would double on the next sync. Fix the code, never the value."""
    tx = {"transaktionsidentitet": None, "transaktionsdatum": DAY, "beloppSkatteverket": -15710, "transaktionstext": TEXT}
    assert compute_dedup_key(tx) == FIRST_KEY

  def test_formats_decimal_amounts_with_js_number_semantics(self) -> None:
    tx = {"transaktionsdatum": DAY, "beloppSkatteverket": Decimal("-15710.50"), "transaktionstext": TEXT}
    assert compute_dedup_key(tx) == "h:5bf604ecb527622aab5ee1d764f832554613532844bc63394fe871b26f6ceb61"

  def test_the_content_signature(self) -> None:
    assert content_signature(DAY, -15710, TEXT) == "2026-07-13|-15710|Arbetsgivaravgift juni 2026"


class TestAssignFileDedupKeys:
  def test_a_unique_row_gets_the_plain_content_hash(self) -> None:
    [entry] = assign_file_dedup_keys([ROW])
    assert (entry.dedup_key, entry.index) == (FIRST_KEY, 0)

  def test_later_identical_rows_get_a_suffix_the_same_every_time(self) -> None:
    for _ in range(2):
      assert [entry.dedup_key for entry in assign_file_dedup_keys([ROW, dict(ROW)])] == [FIRST_KEY, SECOND_KEY]


class TestPartitionFileRows:
  @staticmethod
  def partition(rows: list[dict[str, Any]], *existing: dict[str, Any]) -> FilePartition:
    return partition_file_rows(assign_file_dedup_keys(rows), existing)

  @staticmethod
  def ids(partition: FilePartition) -> tuple[int, list[str], list[str]]:
    """(rows to insert, promoted ids, duplicate ids)"""
    return len(partition.to_insert), [row.existing_id for row in partition.promotions], [row.existing_id for row in partition.duplicates]

  def test_skips_a_row_already_booked_whichever_key_it_has(self) -> None:
    assert self.ids(self.partition([ROW], BOOKED)) == (0, [], ["row-booked"])

  def test_promotes_an_upcoming_row_instead_of_inserting(self) -> None:
    assert self.ids(self.partition([ROW], UPCOMING)) == (0, ["row-upcoming"], [])

  def test_prefers_a_booked_match_over_an_upcoming_one(self) -> None:
    assert self.ids(self.partition([ROW], UPCOMING, BOOKED)) == (0, [], ["row-booked"])

  def test_uses_each_existing_row_at_most_once(self) -> None:
    assert self.ids(self.partition([ROW, dict(ROW)], BOOKED)) == (1, [], ["row-booked"])

  def test_inserts_rows_with_no_content_match(self) -> None:
    assert self.ids(self.partition([{**ROW, "belopp": -999}], BOOKED, UPCOMING)) == (1, [], [])
