"""Ports of src/lib/supabase/__tests__/like-pattern.test.ts and read-in-slices.test.ts."""

from typing import Any

import pytest
from api.auth.like_pattern import escape_like_pattern
from api.auth.read_in_slices import read_in_slices


class TestEscapeLikePattern:
  # These cases lock in that a user-supplied needle reaches an ILIKE pattern with its LIKE metacharacters
  # neutralised: each of `%`, `_`, `\` must match only itself and never expand as a wildcard.
  def test_escapes_a_literal_percent_so_it_matches_only_itself(self) -> None:
    assert escape_like_pattern("50% rabatt") == "50\\% rabatt"

  def test_escapes_a_literal_underscore_so_it_is_not_a_single_char_wildcard(self) -> None:
    assert escape_like_pattern("konto_1930") == "konto\\_1930"

  def test_escapes_a_literal_backslash_so_it_does_not_consume_the_next_char(self) -> None:
    assert escape_like_pattern("a\\b") == "a\\\\b"

  def test_escapes_backslash_percent_and_underscore_together_without_double_escaping(self) -> None:
    assert escape_like_pattern("a\\b%c_d") == "a\\\\b\\%c\\_d"

  def test_leaves_ordinary_text_untouched(self) -> None:
    assert escape_like_pattern("Faktura 2026-0042") == "Faktura 2026-0042"

  def test_caps_the_needle_at_200_characters_to_bound_db_work_on_oversized_input(self) -> None:
    escaped = escape_like_pattern("a" * 250)
    assert escaped == "a" * 200
    assert len(escaped) == 200

  def test_truncates_before_escaping_so_the_source_length_is_the_bound(self) -> None:
    assert escape_like_pattern("%" * 250) == "\\%" * 200


def ids(count: int) -> list[str]:
  return [f"id-{i + 1}" for i in range(count)]


class Recorder:
  """A read that answers one row per id and records the slices it was asked for."""

  def __init__(self, fail: Any = None) -> None:
    self.slices: list[list[str]] = []
    self.fail = fail

  async def read(self, part: list[str]) -> dict[str, Any]:
    self.slices.append(part)
    index = len(self.slices) - 1
    failure = self.fail(part, index) if self.fail else None
    if failure == "throw":
      raise RuntimeError("canceling statement due to statement timeout")
    if failure == "error":
      return {"data": None, "error": {"message": "Request-URI Too Large"}}
    return {"data": [{"id": i} for i in part], "error": None}


@pytest.mark.asyncio
class TestReadInSlices:
  async def test_sends_nothing_for_an_empty_list(self) -> None:
    recorder = Recorder()
    result = await read_in_slices(ids(0), recorder.read)
    assert (result.data, result.error) == ([], None)
    assert recorder.slices == []

  async def test_reads_100_ids_in_one_slice_and_101_in_two_the_rows_in_slice_order(self) -> None:
    one = Recorder()
    assert len((await read_in_slices(ids(100), one.read)).data) == 100
    assert [len(s) for s in one.slices] == [100]

    two = Recorder()
    result = await read_in_slices(ids(101), two.read)
    assert result.error is None
    assert [len(s) for s in two.slices] == [100, 1]
    assert [r["id"] for r in result.data] == ids(101)

  async def test_answers_with_the_first_failed_slice_and_no_rows_and_reads_no_further(self) -> None:
    recorder = Recorder(lambda _part, index: "error" if index == 1 else None)
    result = await read_in_slices(ids(250), recorder.read)
    assert (result.data, result.error) == ([], {"message": "Request-URI Too Large"})
    assert len(recorder.slices) == 2

  async def test_answers_a_slice_that_throws_as_its_error(self) -> None:
    result = await read_in_slices(ids(5), Recorder(lambda *_: "throw").read)
    assert result.data == []
    assert str(result.error) == "canceling statement due to statement timeout"
