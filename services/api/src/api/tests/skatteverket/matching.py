"""The matcher tests' world: open Skatteverket rows and verifikat by name, in the books of a company on 1630 (skattekonto_books.py)."""

from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.skatteverket import skattekonto_match
from api.skatteverket.skattekonto_match import MatchCandidate, OpenRow
from api.tests.banking.ingest_world import failing_statement
from api.tests.fixtures.pg import Line, insert_draft_journal_entry, insert_lines
from api.tests.skatteverket.skattekonto_books import Amount, SkattekontoBooks

type LedgerLine = tuple[str, Amount, Amount]

LINKED_ROWS = "SELECT journal_entry_id, belopp_skatteverket FROM skattekonto_transactions"
SETTLEMENTS = "FROM account_reconciliation_settlements"
STORNO_CHECK = "SELECT account_number, debit_amount, credit_amount"


class Matching:
  def __init__(self, books: SkattekontoBooks) -> None:
    self.books = books
    self.session = books.session
    self.company_id = books.seeded.company_id
    self.names: dict[str, str] = {}
    self.ids: dict[str, str] = {}

  def _name(self, name: str, id_: str) -> str:
    self.names[id_], self.ids[name] = name, id_
    return id_

  async def row(self, name: str, belopp: Amount, text: str = "Inbetalning bokförd", *, on: str, linked_to: str | None = None, **columns: Any) -> OpenRow:
    """A row Skatteverket reported. Ids sort in the order the rows are made, as the matcher reads them."""
    row_id = self._name(name, f"{len(self.names):08x}-0000-4000-8000-{uuid4().hex[:12]}")
    link = UUID(self.ids[linked_to]) if linked_to else None
    await self.books.row(belopp, text, on=on, row_id=row_id, journal_entry_id=link, **columns)
    [stored] = await skattekonto_match._read_rows(self.session, self.company_id, [row_id])
    return skattekonto_match.open_row(stored)

  async def entry(self, name: str, *lines: LedgerLine, on: str, number: int | None = None, **header: Any) -> str:
    """A posted verifikat, by default in series A as an import leaves it."""
    return self._name(name, await self.books.verifikat(*lines, on=on, number=number, **({"voucher_series": "A"} | header)))

  async def draft_entry(self, name: str, *lines: LedgerLine, on: str, status: str = "draft") -> str:
    day = date.fromisoformat(on)
    entry_id = await insert_draft_journal_entry(self.session, self.books.seeded, entry_date=day, fiscal_period_id=await self.books.period(day))
    await insert_lines(self.session, entry_id, [Line(*line) for line in lines])
    if status != "draft":
      await self.books.execute("UPDATE journal_entries SET status = :s WHERE id = :id", s=status, id=entry_id)
    return self._name(name, str(entry_id))

  async def reverse(self, name: str, *mirror: LedgerLine, on: str) -> None:
    """The in-app storno: a mirror verifikat, and the original flipped to reversed."""
    original = UUID(self.ids[name])
    storno = await self.entry(f"storno of {name}", *mirror, on=on, source_type="storno", reverses_id=original)
    await self.books.execute("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :o", s=UUID(storno), o=original)

  async def settle(self, members: Mapping[str, Amount], account: str = "1630") -> UUID:
    """A live settlement holding the verifikat, each at the amount it left open on the account."""
    settlement_id = uuid4()
    for name, amount in members.items():
      await self.books.doors.world.insert(
        "account_reconciliation_settlements",
        company_id=self.company_id,
        settlement_id=settlement_id,
        account_number=account,
        journal_entry_id=UUID(self.ids[name]),
        amount=amount,
        settled_by=self.books.seeded.user_id,
      )
    return settlement_id

  async def undo_settlement(self, settlement_id: UUID) -> None:
    await self.books.execute("UPDATE account_reconciliation_settlements SET undone_at = now() WHERE settlement_id = :s", s=settlement_id)

  async def salary_run(self, *, month: int, **entries: str) -> None:
    """The month's declared salary run, with its verifikat by column (avgifter_entry_id="name")."""
    owner = {"company_id": self.company_id, "user_id": self.books.seeded.user_id, "period_year": 2026, "period_month": month}
    booked = {column: UUID(self.ids[name]) for column, name in entries.items()}
    insert = self.books.doors.world.insert
    run_id = await insert("salary_runs", **owner, payment_date=date(2026, month, 25), status="booked", **booked)
    await insert("agi_declarations", **owner, salary_run_id=UUID(run_id), xml_content="<Skatteverket/>", individuppgifter="[]", status="generated")

  def failing(self, needle: str) -> AbstractAsyncContextManager[None]:
    """Every statement holding `needle` fails while the block runs."""
    return failing_statement(self.session, needle, "canceling statement due to statement timeout")

  async def answer(self, *rows: OpenRow, account: str | None = None) -> dict[str, MatchCandidate] | None:
    """The bulk matcher's proposals by row name, None when a read failed."""
    found = await skattekonto_match.find_match_suggestions_bulk(self.session, self.company_id, rows, account)
    return None if found is None else {self.names[row_id]: candidate for row_id, candidate in found.items()}

  async def suggestions(self, *rows: OpenRow, account: str | None = None) -> dict[str, MatchCandidate]:
    found = await self.answer(*rows, account=account)
    assert found is not None
    return found

  async def proposed(self, *rows: OpenRow, account: str | None = None) -> dict[str, str]:
    """The proposed verifikat's name by row name."""
    return {name: self.entry_name(candidate) for name, candidate in (await self.suggestions(*rows, account=account)).items()}

  async def candidates(self, row: OpenRow) -> list[MatchCandidate]:
    """The match dialog's list for one row."""
    return await skattekonto_match.find_match_candidates(self.session, self.company_id, row.id)

  async def twins(self, *rows: OpenRow, account: str | None = None) -> dict[str, list[MatchCandidate]]:
    """The booking guard's answer by row name."""
    found = await skattekonto_match.find_ledger_twin_candidates(self.session, self.company_id, rows, account)
    return {self.names[row_id]: candidates for row_id, candidates in found.items()}

  async def group(self, *rows: OpenRow, account: str | None = None) -> list[MatchCandidate]:
    """The verifikat offered for the ticked rows."""
    return await skattekonto_match.find_group_match_candidates(self.session, self.company_id, [row.id for row in rows], account)

  async def match(self, row: OpenRow, entry: str, *also: OpenRow) -> None:
    """Link the row, and the others with it, to the verifikat of that name or id."""
    await skattekonto_match.match_skattekonto_to_entry(self.session, self.company_id, row.id, self.ids.get(entry, entry), [other.id for other in also])

  async def link_of(self, row: OpenRow) -> str | None:
    linked = await self.books.linked(row.id)
    return self.names[linked] if linked else None

  def entry_name(self, candidate: MatchCandidate) -> str:
    return self.names[candidate.journal_entry_id]

  def entries(self, candidates: Sequence[MatchCandidate]) -> list[str]:
    return [self.entry_name(candidate) for candidate in candidates]

  def companions(self, candidate: MatchCandidate) -> list[str]:
    return sorted(self.names[row.id] for row in candidate.combined_with)


def watch_windows(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
  """The entry dates each ledger read covers."""
  seen: list[tuple[str, str]] = []
  read = skattekonto_match._load_entry_views

  async def reading(session: Any, company_id: Any, from_: str, to: str, account: str) -> Any:
    seen.append((from_, to))
    return await read(session, company_id, from_, to, account)

  monkeypatch.setattr(skattekonto_match, "_load_entry_views", reading)
  return seen
