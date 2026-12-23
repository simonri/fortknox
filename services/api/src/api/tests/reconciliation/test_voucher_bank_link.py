"""src/lib/reconciliation/__tests__/voucher-bank-link.test.ts: a typed verifikat meets the bank rows that are already in
(crm#1958).

The real sweep and the real matcher run here on real rows: what is under test is that posting one verifikat reaches the
matcher with the right account, window and filter, and that the matcher's own rule then decides. The first case is the
reported one: a bank booking was reversed and the same payment typed again by hand on the same date, and the bank row
stayed open beside the verifikat that books it. Where the TS asserted the mock's calls (the rpc arguments, the tables
read), the tests assert what the sweep was asked for, or that it was never asked.
"""

import json
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.correction_chain import MAX_CHAIN_WALK
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import voucher_bank_link
from api.reconciliation.voucher_bank_link import link_open_bank_rows_to_corrected_voucher, link_open_bank_rows_to_voucher, link_other_account_rows
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.reconciliation.fakes import install_fakes
from api.tests.reconciliation.rows import L, bank_lines, cash_account, entry, failing_statements, transaction, tx_row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

DAY = date(2026, 9, 1)
NOTHING = {"linked": 0, "suggested": 0}
LINKED = {"linked": 1, "suggested": 0}


@pytest.fixture(autouse=True)
def fakes(monkeypatch: pytest.MonkeyPatch) -> None:
  install_fakes(monkeypatch)


class Log:
  """makeLog(): the messages each level was given."""

  def __init__(self) -> None:
    self.infos: list[str] = []
    self.warnings: list[str] = []
    self.errors: list[str] = []

  def info(self, message: str, **_: Any) -> None:
    self.infos.append(message)

  def warning(self, message: str, **_: Any) -> None:
    self.warnings.append(message)

  def error(self, message: str, **_: Any) -> None:
    self.errors.append(message)


class Asked:
  """What each account's run of the matcher was asked for; the real one answers."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.runs: list[dict[str, Any]] = []
    real = bank.run_reconciliation

    async def run(session: Any, company_id: Any, user_id: Any, **options: Any) -> Any:
      self.runs.append({"company_id": company_id, **options})
      return await real(session, company_id, user_id, **options)

    monkeypatch.setattr(bank, "run_reconciliation", run)

  @property
  def accounts(self) -> list[str]:
    return [run["account_number"] for run in self.runs]


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> Asked:
  return Asked(monkeypatch)


class Books:
  """A company whose checking account 1930 is bank-fed: the autogiro row the feed imported weeks before the verifikat
  was typed, and the verifikat that books it."""

  def __init__(self, session: AsyncSession, s: Seeded, checking: UUID) -> None:
    self.session, self.s, self.checking = session, s, checking

  async def row(self, *, on: date = DAY, amount: str = "-61.25", cash: UUID | None = None) -> UUID:
    return await transaction(self.session, self.s, amount, on, cash_account_id=cash or self.checking, description="Autogiro")

  async def typed(self, number: int = 48, *, on: date = DAY, **options: Any) -> UUID:
    return await entry(self.session, self.s, number, bank_lines("-61.25", other="2890"), on=on, description="Bank till kortskuld", **options)

  def voucher(self, entry_id: UUID, *accounts: str, on: date = DAY) -> dict[str, Any]:
    return {"journal_entry_id": str(entry_id), "entry_date": on.isoformat(), "lines": [{"account_number": a} for a in accounts or ("1930", "2890")]}

  async def meet(self, voucher: dict[str, Any]) -> tuple[dict[str, int], Log]:
    log = Log()
    return await link_open_bank_rows_to_voucher(self.session, self.s.company_id, self.s.user_id, voucher, log), log

  async def corrected(self, entry_id: UUID, company_id: UUID | None = None) -> tuple[dict[str, int], Log]:
    log = Log()
    return await link_open_bank_rows_to_corrected_voucher(self.session, company_id or self.s.company_id, self.s.user_id, entry_id, log), log

  async def pointer(self, row_id: UUID) -> str | None:
    pointer = (await tx_row(self.session, row_id))["journal_entry_id"]
    return str(pointer) if pointer else None

  async def unlinked(self, row_id: UUID, previous_state: dict[str, Any]) -> None:
    await self.session.execute(
      text("INSERT INTO payment_match_log (user_id, transaction_id, action, previous_state) VALUES (:u, :t, 'unmatched', CAST(:p AS jsonb))"),
      {"u": self.s.user_id, "t": row_id, "p": json.dumps(previous_state)},
    )


@pytest_asyncio.fixture
async def books(session: AsyncSession, tenant: Seeded) -> Books:
  return Books(session, tenant, await cash_account(session, tenant.company_id, "1930", is_primary=True))


class TestLinkOpenBankRowsToVoucher:
  async def test_links_the_open_bank_row_a_typed_verifikat_books_same_account_date_and_amount(self, session: AsyncSession, books: Books) -> None:
    """crm#1958."""
    row, typed = await books.row(), await books.typed()

    result, _ = await books.meet(books.voucher(typed))

    assert result == LINKED
    written = await tx_row(session, row)
    assert (str(written["journal_entry_id"]), written["reconciliation_method"], written["is_business"]) == (str(typed), "auto_exact", True)

  async def test_asks_the_matcher_about_the_verifikats_own_accounts_inside_the_reach_of_its_date_rule(self, books: Books, asked: Asked) -> None:
    await books.row()
    typed = await books.typed()

    await books.meet(books.voucher(typed))

    assert len(asked.runs) == 1
    run = asked.runs[0]
    assert (run["company_id"], run["account_number"], run["date_from"], run["date_to"]) == (books.s.company_id, "1930", "2026-08-29", "2026-09-04")
    assert run["only_journal_entry_ids"] == [str(typed)]

  async def test_leaves_a_suggestion_on_the_row_not_a_link_when_the_verifikat_is_dated_a_day_off(self, session: AsyncSession, books: Books) -> None:
    before = date(2026, 8, 31)
    row, typed = await books.row(), await books.typed(on=before)

    result, _ = await books.meet(books.voucher(typed, on=before))

    assert result == {"linked": 0, "suggested": 1}
    written = await session.execute(
      text("SELECT journal_entry_id, potential_journal_entry_id::text, potential_match_method FROM transactions WHERE id = :id"), {"id": row}
    )
    assert tuple(written.one()) == (None, str(typed), "auto_date_range")

  async def test_does_not_guess_between_two_open_rows_that_fit_equally_both_stay_for_a_person_to_pick(self, books: Books) -> None:
    rows, typed = [await books.row(), await books.row()], await books.typed()

    result, _ = await books.meet(books.voucher(typed))

    assert result == NOTHING
    assert [await books.pointer(row) for row in rows] == [None, None]

  @pytest.mark.parametrize("voucher_number", [12, 60], ids=["posted before it in the ledger order", "posted after it in the ledger order"])
  async def test_never_takes_a_row_another_unlinked_verifikat_books_as_well(self, session: AsyncSession, books: Books, voucher_number: int) -> None:
    row, typed = await books.row(), await books.typed()
    await books.typed(voucher_number)

    result, _ = await books.meet(books.voucher(typed))

    assert result == NOTHING
    written = await tx_row(session, row)
    assert (written["journal_entry_id"], written["potential_journal_entry_id"]) == (None, None)

  async def test_still_links_the_exact_pair_when_the_only_rivals_are_weaker_a_verifikat_and_a_row_a_day_off(self, books: Books) -> None:
    row, later = await books.row(), await books.row(on=date(2026, 9, 2))
    await books.typed(12, on=date(2026, 8, 31))
    typed = await books.typed()

    result, _ = await books.meet(books.voucher(typed))

    assert result == LINKED
    assert (await books.pointer(row), await books.pointer(later)) == (str(typed), None)

  async def test_runs_no_matcher_for_a_verifikat_with_no_line_on_a_bank_fed_account(self, books: Books, asked: Asked) -> None:
    await books.row()
    typed = await books.typed()

    result, log = await books.meet(books.voucher(typed, "5420", "2641", "2440"))

    assert (result, asked.runs, log.errors) == (NOTHING, [], [])

  async def test_asks_about_a_bank_fed_account_outside_the_19xx_range_too(self, session: AsyncSession, books: Books, asked: Asked) -> None:
    """cash_accounts decides, never an account range (the TS's card on 2890; a payout account here: the database now
    asks more of a card's row)."""
    await cash_account(session, books.s.company_id, "1686")
    typed = await books.typed()

    await books.meet(books.voucher(typed, "1930", "1686", "6570"))

    assert asked.accounts == ["1686", "1930"]

  async def test_links_a_typed_transfer_to_its_row_on_each_account(self, session: AsyncSession, books: Books) -> None:
    """The second account still finds it once the first has linked it."""
    savings = await cash_account(session, books.s.company_id, "1940")
    transfer = await entry(session, books.s, 48, bank_lines(-5000, other="1940"), on=DAY)
    out, into = await books.row(amount="-5000"), await books.row(amount="5000", cash=savings)

    result, _ = await books.meet(books.voucher(transfer, "1930", "1940"))

    assert result == {"linked": 2, "suggested": 0}
    assert [await books.pointer(row) for row in (out, into)] == [str(transfer)] * 2

  async def test_never_fails_the_posting_when_the_matcher_cannot_run_the_row_stays_open_and_the_failure_is_logged(
    self, session: AsyncSession, books: Books
  ) -> None:
    row, typed = await books.row(), await books.typed()

    async with failing_statements(session, "FROM cash_accounts", "connection reset", "08006"):
      result, log = await books.meet(books.voucher(typed))

    assert result == NOTHING
    assert len(log.errors) == 1
    assert await books.pointer(row) is None

  async def test_says_so_when_an_account_run_failed_and_links_nothing(self, session: AsyncSession, books: Books) -> None:
    row, typed = await books.row(), await books.typed()

    async with failing_statements(session, "FROM open_bank_rows", "statement timeout", "57014"):
      result, log = await books.meet(books.voucher(typed))

    assert result == NOTHING
    assert (len(log.warnings), log.errors) == (1, [])
    assert await books.pointer(row) is None


class TestLinkOtherAccountRows:
  """A booked bank row meets its verifikat's other accounts."""

  async def test_links_the_other_accounts_open_row_and_asks_nothing_about_the_booked_rows_own_account(
    self, session: AsyncSession, books: Books, asked: Asked
  ) -> None:
    savings = await cash_account(session, books.s.company_id, "1940")
    transfer = await entry(session, books.s, 48, bank_lines(-5000, other="1940"), on=DAY)
    await transaction(session, books.s, -5000, DAY, cash_account_id=books.checking, journal_entry_id=transfer)
    into = await books.row(amount="5000", cash=savings)

    result = await link_other_account_rows(session, books.s.company_id, books.s.user_id, books.voucher(transfer, "1940", "1930"), ["1930"], Log())

    assert (result, asked.accounts) == (LINKED, ["1940"])
    written = await tx_row(session, into)
    assert (str(written["journal_entry_id"]), written["reconciliation_method"]) == (str(transfer), "auto_exact")

  async def test_runs_no_matcher_when_the_verifikat_books_no_other_bank_fed_account(self, session: AsyncSession, books: Books, asked: Asked) -> None:
    await cash_account(session, books.s.company_id, "1940")
    result = await link_other_account_rows(session, books.s.company_id, books.s.user_id, books.voucher(uuid4(), "1930", "6570"), ["1930"], Log())
    assert (result, asked.runs) == (NOTHING, [])


async def chain_behind(books: Books, *statuses: str) -> tuple[UUID, list[UUID]]:
  """A rättelse chain, oldest first with the given statuses, and the typed verifikat that corrected its last one. The
  earlier ones book no bank line, so none rivals it."""
  ids: list[UUID] = []
  for number, status in enumerate(statuses, start=100):
    lines = (L("5410", debit_amount=1), L("2890", credit_amount=1))
    parent = ids[-1] if ids else None
    ids.append(await entry(books.session, books.s, number, lines, on=DAY, source_type="correction" if parent else "manual", correction_of_id=parent))
    if status == "reversed":
      await books.session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": ids[-1]})
  return await books.typed(source_type="correction", correction_of_id=ids[-1]), ids


class TestLinkOpenBankRowsToCorrectedVoucher:
  """The same meeting after a rättelse. The case behind it: a card purchase typed on the credit account, then given its
  payment from 1930 by a line rättelse an hour later; the bank row the feed had brought in stayed open beside the
  verifikat that now books it."""

  async def test_links_the_open_row_the_verifikat_books_once_a_rattelse_gave_it_the_bank_line(self, session: AsyncSession, books: Books, asked: Asked) -> None:
    row, typed = await books.row(), await books.typed()

    result, _ = await books.corrected(typed)

    assert result == LINKED
    written = await tx_row(session, row)
    assert (str(written["journal_entry_id"]), written["reconciliation_method"]) == (str(typed), "auto_exact")
    # The verifikat's date as the rättelse left it sets the window.
    assert [(r["account_number"], r["date_from"], r["date_to"]) for r in asked.runs] == [("1930", "2026-08-29", "2026-09-04")]

  async def test_reads_the_verifikat_in_the_company_it_was_corrected_in(self, session: AsyncSession, books: Books, asked: Asked) -> None:
    row, typed = await books.row(), await books.typed()
    other = await seed_company(session)

    result, _ = await books.corrected(typed, company_id=other.company_id)

    assert (result, asked.runs) == (NOTHING, [])
    assert await books.pointer(row) is None

  async def test_leaves_a_verifikat_somebody_once_unlinked_from_a_bank_row_to_a_person(self, books: Books, asked: Asked) -> None:
    row, typed = await books.row(), await books.typed()
    await books.unlinked(row, {"journal_entry_id": str(typed)})

    result, log = await books.corrected(typed)

    assert (result, asked.runs, len(log.infos)) == (NOTHING, [], 1)
    assert await books.pointer(row) is None

  async def test_reads_the_koppla_bort_history_as_the_pointer_and_among_a_split_rows_verifikat_never_an_ignores_release(self, books: Books) -> None:
    row, typed = await books.row(), await books.typed()
    # Another verifikat's, and an ignore's release (it carries a reason): neither is this verifikat's koppla bort.
    await books.unlinked(row, {"journal_entry_id": str(uuid4()), "journal_entry_ids": [str(uuid4())]})
    await books.unlinked(row, {"journal_entry_id": str(typed), "reason": "ignored"})
    assert await voucher_bank_link._any_unlinked_from_bank_row(books.session, [str(typed)]) is False

    await books.unlinked(row, {"journal_entry_id": str(uuid4()), "journal_entry_ids": [str(uuid4()), str(typed)]})

    assert (await books.corrected(typed))[0] == NOTHING

  async def test_leaves_a_later_rattelse_of_a_verifikat_somebody_once_unlinked_to_a_person_however_far_down_the_chain(self, books: Books) -> None:
    row = await books.row()
    typed, chain = await chain_behind(books, "reversed", "reversed")
    await books.unlinked(row, {"journal_entry_id": str(chain[0])})

    result, _ = await books.corrected(typed)

    assert result == NOTHING
    assert await books.pointer(row) is None

  async def test_links_the_corrected_verifikat_when_nobody_unlinked_anything_in_its_chain(self, books: Books) -> None:
    row = await books.row()
    typed, _ = await chain_behind(books, "reversed")

    assert (await books.corrected(typed))[0] == LINKED
    assert await books.pointer(row) == str(typed)

  async def test_meets_nothing_for_a_later_rattelse_of_a_moved_one_a_verifikat_further_up_the_chain_still_stands(self, books: Books) -> None:
    row = await books.row()
    typed, _ = await chain_behind(books, "posted", "reversed")

    result, log = await books.corrected(typed)

    assert (result, len(log.infos)) == (NOTHING, 1)
    assert await books.pointer(row) is None

  async def test_links_behind_a_chain_of_exactly_max_chain_walk_rattelser_the_walk_reads_all_of_it(self, books: Books) -> None:
    row = await books.row()
    typed, _ = await chain_behind(books, *["reversed"] * MAX_CHAIN_WALK)

    assert (await books.corrected(typed))[0] == LINKED
    assert await books.pointer(row) == str(typed)

  async def test_meets_nothing_behind_a_longer_chain_what_the_walk_did_not_read_could_be_unlinked_or_still_stand(self, books: Books) -> None:
    row = await books.row()
    typed, _ = await chain_behind(books, *["reversed"] * (MAX_CHAIN_WALK + 1))

    result, log = await books.corrected(typed)

    assert (result, len(log.infos)) == (NOTHING, 1)
    assert await books.pointer(row) is None

  async def test_meets_nothing_for_a_rattelse_whose_original_still_stands(self, books: Books, asked: Asked) -> None:
    """A locked year corrected in the first open period."""
    row = await books.row()
    typed, _ = await chain_behind(books, "posted")

    result, _ = await books.corrected(typed)

    assert (result, asked.runs) == (NOTHING, [])
    assert await books.pointer(row) is None

  async def test_links_nothing_when_the_koppla_bort_history_cannot_be_read_and_says_so(self, session: AsyncSession, books: Books) -> None:
    row, typed = await books.row(), await books.typed()

    async with failing_statements(session, "FROM payment_match_log", "connection reset", "08006"):
      result, log = await books.corrected(typed)

    assert (result, len(log.errors)) == (NOTHING, 1)
    assert await books.pointer(row) is None

  @pytest.mark.parametrize("state", ["reversed", "draft", "cancelled", "not found"])
  async def test_meets_nothing_for_a_verifikat_that_is(self, session: AsyncSession, books: Books, asked: Asked, state: str) -> None:
    await books.row()
    if state == "not found":
      typed = uuid4()
    else:
      typed = await books.typed(status="posted" if state == "reversed" else "draft")
      await session.execute(text("UPDATE journal_entries SET status = :s WHERE id = :id"), {"s": state, "id": typed})

    result, log = await books.corrected(typed)

    assert (result, asked.runs, log.errors) == (NOTHING, [], [])

  async def test_never_fails_the_rattelse_when_the_verifikat_cannot_be_read_the_row_stays_open_and_the_failure_is_logged(
    self, session: AsyncSession, books: Books
  ) -> None:
    row, typed = await books.row(), await books.typed()

    async with failing_statements(session, "FROM journal_entries je", "connection reset", "08006"):
      result, log = await books.corrected(typed)

    assert (result, len(log.errors)) == (NOTHING, 1)
    assert await books.pointer(row) is None
