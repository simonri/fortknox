"""The skattekonto matcher against Accounted, recorded by docs/port/tools/parity/record_skatteverket.py. The books are in memory: the reads
are run on the real database by tests/skatteverket/test_skattekonto_match*.py."""

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any, Self

import pytest
from api.skatteverket import skattekonto_cancelled_entries, skattekonto_match
from api.skatteverket.skattekonto_match import (
  MatchCandidate,
  Period,
  find_group_match_candidates,
  find_ledger_twin_candidates,
  find_match_suggestions_bulk,
  open_row,
  parse_agi_period,
)

ACCOUNT = "1630"


def test_the_agi_period(parity_fixture: Any, assert_parity: Any) -> None:
  def period(text: str) -> dict[str, int] | None:
    found = parse_agi_period(text)
    return {"year": found[0], "month": found[1]} if found else None

  fixture = parity_fixture("skatteverket/skattekonto_agi_period.expected.json.gz")
  assert {case.result is None for case in fixture.cases} == {True, False}
  assert_parity(period, fixture)


class _Session:
  @asynccontextmanager
  async def begin_nested(self) -> AsyncIterator[None]:
    yield


class _Filter:
  """The entry filters the matcher uses, over the books' verifikat."""

  def __init__(self, entries: Sequence[dict[str, Any]]) -> None:
    self.entries = list(entries)

  def eq(self, _column: str, _value: Any) -> Self:
    return self

  def in_(self, _column: str, _values: Any) -> Self:
    return self

  def gte(self, column: str, value: str) -> Self:
    self.entries = [entry for entry in self.entries if entry[column] >= value]
    return self

  def lte(self, column: str, value: str) -> Self:
    self.entries = [entry for entry in self.entries if entry[column] <= value]
    return self


class _Books:
  def __init__(self, rows: list[dict[str, Any]], entries: list[dict[str, Any]], declared: Mapping[str, str]) -> None:
    self.rows = [{**row, "is_ignored": False, "status": "booked"} for row in rows]
    self.lines = {entry["id"]: entry["lines"] for entry in entries}
    header = {"voucher_series": "A", "status": "posted", "reverses_id": None, "reversed_by_id": None}
    self.entries = [{key: value for key, value in entry.items() if key != "lines"} | header for entry in entries]
    self.declared: dict[Period, set[str]] = {(int(month[:4]), int(month[5:])): {entry} for month, entry in declared.items()}

  async def fetch_entry_lines(self, _session: Any, *, filter_entries: Any, **_: Any) -> list[dict[str, Any]]:
    return [
      {"debit_amount": debit, "credit_amount": credit, "journal_entries": entry}
      for entry in filter_entries(_Filter(self.entries)).entries
      for account, debit, credit in self.lines[entry["id"]]
      if account == ACCOUNT
    ]

  async def fetch_lines_by_entry_ids(self, _session: Any, entry_ids: list[str], _columns: str) -> list[dict[str, Any]]:
    return [
      {"journal_entry_id": entry_id, "account_number": account, "debit_amount": debit, "credit_amount": credit}
      for entry_id in entry_ids
      for account, debit, credit in self.lines[entry_id]
    ]

  async def linked_rows(self, _session: Any, _company_id: Any, entry_ids: Sequence[str]) -> list[dict[str, Any]]:
    return [row for row in self.rows if row["journal_entry_id"] in entry_ids]

  async def agi_entries(self, _session: Any, _company_id: Any, periods: set[Period]) -> dict[Period, set[str]]:
    return {period: entries for period, entries in self.declared.items() if period in periods}

  async def select_rows(self, _session: Any, _sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The two row reads: the selection by id, and the open rows of some days."""
    if "ids" in params:
      return [row for row in self.rows if row["id"] in params["ids"]]
    return [row for row in self.rows if not row["journal_entry_id"] and params["from_"] <= row["transaktionsdatum"] <= params["to"]]

  def use(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_settlements(*_: Any) -> list[Any]:
      return []

    for module in (skattekonto_match, skattekonto_cancelled_entries):
      monkeypatch.setattr(module, "fetch_entry_lines", self.fetch_entry_lines)
    monkeypatch.setattr(skattekonto_cancelled_entries, "fetch_lines_by_entry_ids", self.fetch_lines_by_entry_ids)
    monkeypatch.setattr(skattekonto_match, "fetch_live_ledger_settlements", no_settlements)
    monkeypatch.setattr(skattekonto_match, "_read_linked_rows", self.linked_rows)
    monkeypatch.setattr(skattekonto_match, "_load_agi_entry_index", self.agi_entries)
    monkeypatch.setattr(skattekonto_match.db, "rows", self.select_rows)


def summary(candidate: MatchCandidate) -> dict[str, Any]:
  return {
    "entry": candidate.journal_entry_id,
    "amount": candidate.matched_amount,
    "side": candidate.matched_side,
    "agi": candidate.matched_via_agi_period,
    "entry_total": candidate.matched_via_entry_total,
    "combined_with": [row.id for row in candidate.combined_with],
    "combined_total": candidate.combined_total,
    "joins": candidate.joins_linked_count,
  }


def test_the_matcher(parity_fixture: Any, assert_parity: Any, monkeypatch: pytest.MonkeyPatch) -> None:
  async def match(books: _Books, selection: list[str]) -> dict[str, Any]:
    session: Any = _Session()
    rows = [open_row(row) for row in books.rows]
    proposed = await find_match_suggestions_bulk(session, "company", rows, ACCOUNT)
    assert proposed is not None
    twins = await find_ledger_twin_candidates(session, "company", [row for row in rows if not row.journal_entry_id], ACCOUNT)
    group = await find_group_match_candidates(session, "company", selection, ACCOUNT)
    return {
      "proposed": {row_id: summary(candidate) for row_id, candidate in proposed.items()},
      "twins": {row_id: [summary(candidate) for candidate in candidates] for row_id, candidates in twins.items()},
      "group": [summary(candidate) for candidate in group],
    }

  def run(books: dict[str, Any], selection: list[str]) -> dict[str, Any]:
    in_memory = _Books(**books)
    in_memory.use(monkeypatch)
    return asyncio.run(match(in_memory, selection))

  fixture = parity_fixture("skatteverket/skattekonto_match.expected.json.gz")
  proposals = [candidate for case in fixture.cases for candidate in case.result["proposed"].values()]
  twins = [candidate for case in fixture.cases for candidates in case.result["twins"].values() for candidate in candidates]
  for candidates in (proposals, twins, [candidate for case in fixture.cases for candidate in case.result["group"]]):
    assert {candidate["side"] for candidate in candidates} == {"debit", "credit"}
    assert any(candidate["joins"] for candidate in candidates)
    assert any(candidate["entry_total"] for candidate in candidates)
  assert {len(candidate["combined_with"]) for candidate in twins} == {0, 1, 2, 3}
  assert {candidate["agi"] for candidate in proposals} == {candidate["agi"] for candidate in twins} == {True, False}
  assert_parity(run, fixture)
