"""The SIE job's contract: chunk limits, payload identity, resumption and the final ordinals (port of
src/lib/import/__tests__/sie-job-contract.test.ts and sie-final-ordinals.test.ts)."""

import pytest
from api.sie.job_contract import (
  CHUNK_BYTES,
  FILE_VOUCHERS,
  canonical_json,
  chunk_sie_entries,
  hash_sie_payload,
  is_sie_job_unresolved,
  resumed_sie_state,
  sealed_sie_final_ordinals,
  sie_final_ordinals,
  sie_retry_delay_seconds,
)

LEGACY = {"openingBalance": 50_000, "adjustment": 50_001}
LARGE = {"openingBalance": 1_000_000, "adjustment": 1_000_001}


class TestDurableBoundaries:
  def test_resumes_a_committed_middle_chunk_without_finalizing_the_unfinished_file(self) -> None:
    assert resumed_sie_state("vouchers", 7, 30) == "running"
    assert resumed_sie_state("vouchers", 30, 30) == "finalizing"
    assert resumed_sie_state("undo", 30, 30) == "undoing"
    assert resumed_sie_state("prepare", 0, 0) == "preparing"

  def test_bounds_line_heavy_vouchers_without_splitting_one(self) -> None:
    entries = [{"sourceId": f"A{i}", "lines": [{"account": "1930"}] * 800} for i in range(3)]
    chunks = list(chunk_sie_entries(entries))
    assert [len(chunk) for chunk in chunks] == [2, 1]
    assert [entry for chunk in chunks for entry in chunk] == entries

  def test_bounds_utf8_bytes_and_names_a_single_oversized_voucher(self) -> None:
    with pytest.raises(ValueError, match="A17"):
      list(chunk_sie_entries([{"sourceId": "A17", "lines": [{"text": "å" * (CHUNK_BYTES // 2)}]}]))
    smaller = {"sourceId": "A18", "lines": [{"text": "å" * 300_000}]}
    assert [len(chunk) for chunk in chunk_sie_entries([smaller, smaller])] == [1, 1]

  def test_splits_a_6000_voucher_file_without_dropping_or_duplicating_ordinals(self) -> None:
    entries = [{"sourceId": f"A{i + 1}", "lines": [{}, {}]} for i in range(6000)]
    chunks = list(chunk_sie_entries(entries))
    assert len(chunks) == 30
    assert [entry for chunk in chunks for entry in chunk] == entries

  def test_matches_identical_objects_but_detects_changed_accounting_content(self) -> None:
    given = hash_sie_payload({"account": "1930", "amount": 10})
    assert given == hash_sie_payload({"amount": 10, "account": "1930"})
    assert given != hash_sie_payload({"account": "1940", "amount": 10})
    assert hash_sie_payload([1, 2]) != hash_sie_payload([2, 1])

  def test_orders_keys_as_localecompare_does(self) -> None:
    assert canonical_json({"b": 1.0, "B": 2, "a": {"å": None, "z": "ö"}}) == '{"a":{"å":null,"z":"ö"},"b":1,"B":2}'

  def test_backs_off_exhausted_retries(self) -> None:
    assert [sie_retry_delay_seconds(n) for n in (1, 2, 3, 4)] == [15, 30, 60, 120]
    assert sie_retry_delay_seconds(100) == 3600

  def test_only_an_ended_job_is_resolved(self) -> None:
    assert [state for state in ("queued", "paused", "completed", "undone", "failed", "undoing") if is_sie_job_unresolved(state)] == [
      "queued",
      "paused",
      "undoing",
    ]


class TestFinalOrdinals:
  def test_keeps_50_000_and_50_001_up_to_the_old_limit(self) -> None:
    assert sie_final_ordinals(1) == LEGACY
    assert sie_final_ordinals(50_000) == LEGACY

  def test_puts_them_past_every_voucher_of_a_larger_file_clear_of_the_undo_receipts(self) -> None:
    assert sie_final_ordinals(50_001) == LARGE
    assert sie_final_ordinals(FILE_VOUCHERS) == LARGE
    # An undo receipt is numbered by the lowest ordinal it reverses; the restore receipts take 150 000 to 179 999.
    assert FILE_VOUCHERS - 1 < 150_000
    assert LARGE["openingBalance"] >= 180_000

  def test_reads_the_pair_the_job_sealed(self) -> None:
    assert sealed_sie_final_ordinals({"finalOrdinals": LARGE}) == LARGE

  def test_answers_the_old_pair_for_a_job_sealed_without_one(self) -> None:
    assert sealed_sie_final_ordinals({}) == LEGACY
    assert sealed_sie_final_ordinals({"finalOrdinals": {"adjustment": "x"}}) == LEGACY
