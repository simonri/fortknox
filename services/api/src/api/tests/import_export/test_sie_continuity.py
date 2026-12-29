"""What a year opens on in the books against what its SIE file states (crm#1099; port of
src/lib/import/__tests__/sie-continuity.test.ts, 33 cases), on real books where the TS queued a mocked client. All amounts
are invented."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.sie import continuity
from api.sie.continuity import (
  append_opening_balance_differences,
  books_match_file_previous_year,
  compare_opening_balances,
  continuity_notices,
  continuity_warnings,
  diagnose_carried_forward_differences,
  diagnose_opening_balance_continuity,
  file_opening_balance_by_account,
  file_previous_closing_by_account,
  find_source_opening_balance_edits,
)
from api.sie.effective_balances import get_effective_opening_balances
from api.sie.parser import parse_sie_file
from api.tests.fixtures.pg import Line, Seeded, insert_company, insert_company_member, insert_fiscal_period, insert_posted_journal_entry, insert_user
from api.tests.import_export.arcim import insert_sie_import
from api.tests.import_export.sie_files import balances, mapping
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SECOND_YEAR = "\n".join(
  [
    "#FLAGGA 0",
    "#FORMAT PC8",
    "#SIETYP 4",
    '#PROGRAM "Testprogram" 1.0',
    "#GEN 20260316",
    '#FNAMN "Testbolaget AB"',
    "#ORGNR 556677-8899",
    "#RAR 0 20190101 20191231",
    "#RAR -1 20180101 20181231",
    '#KONTO 1730 "Förutbetalda försäkringspremier"',
    '#KONTO 1930 "Företagskonto"',
    '#KONTO 2099 "Årets resultat"',
    '#KONTO 2990 "Övriga upplupna kostnader"',
    '#KONTO 3001 "Försäljning"',
    "#UB -1 1730 200.00",
    "#UB -1 1930 5000.00",
    "#UB -1 2099 -4200.00",
    "#UB -1 2990 -1000.00",
    "#IB 0 1730 700.00",
    "#IB 0 1930 5000.00",
    "#IB 0 2099 -4200.00",
    "#IB 0 2990 -1500.00",
    '#VER A 1 20190315 "Försäljning"',
    "{",
    "#TRANS 1930 {} 100.00",
    "#TRANS 3001 {} -100.00",
    "}",
  ]
)
"""A year whose source system changed two opening balances by hand: 500 onto 1730 and 2990 without a voucher, so #IB 0 is no
longer #UB -1."""


def identity(*accounts: str) -> list[dict[str, Any]]:
  return [mapping(account, account) for account in accounts]


MAPPINGS = identity("1730", "1930", "2099", "2990", "3001")


def row(account: str, file: int, books: int) -> dict[str, Any]:
  return {"account": account, "file": file, "books": books, "difference": books - file}


def edit(account: str, previous: int, opening: int) -> dict[str, Any]:
  return {"account": account, "previousClosing": previous, "opening": opening, "difference": opening - previous}


DIFFERENCES: Any = [row("1730", 700, 200), row("2990", -1500, -1000)]
"""What the first year's books open 2019 on, against the file's #IB."""
EDITS = [edit("1730", 200, 700), edit("2990", -1000, -1500)]


class TestFindSourceOpeningBalanceEdits:
  def test_lists_the_accounts_whose_opening_is_not_the_files_own_previous_closing(self) -> None:
    assert find_source_opening_balance_edits(parse_sie_file(SECOND_YEAR)) == EDITS

  def test_a_missing_record_is_a_zero_balance(self) -> None:
    parsed = parse_sie_file(SECOND_YEAR.replace("#UB -1 1730 200.00\n", ""))
    assert find_source_opening_balance_edits(parsed)[0] == edit("1730", 0, 700)

  def test_a_first_year_has_nothing_to_compare(self) -> None:
    first_year = "\n".join(line for line in SECOND_YEAR.split("\n") if not line.startswith("#UB -1"))
    assert find_source_opening_balance_edits(parse_sie_file(first_year)) == []


class TestFilePreviousClosingByAccount:
  def test_maps_the_previous_closing_and_sums_two_sources_on_one_target(self) -> None:
    closing = [*balances(("1910", 300), ("1930", 5000), year=-1), *balances(("1930", 9999))]
    assert file_previous_closing_by_account(closing, [mapping("1930", "1930"), mapping("1910", "1930")]) == {"1930": 5300}

  def test_is_none_for_a_file_without_a_previous_year(self) -> None:
    assert file_previous_closing_by_account(balances(("1930", 1)), identity("1930")) is None

  def test_is_none_when_the_previous_year_is_zeros_only(self) -> None:
    """Books without earlier years open on zero everywhere and would match it."""
    assert file_previous_closing_by_account(balances(("1930", 0), ("2081", 0), year=-1), identity("1930", "2081")) is None


def match(differences: Any, source: str = SECOND_YEAR, mappings: list[dict[str, Any]] = MAPPINGS, **file: Any) -> bool:
  parsed = parse_sie_file(source)
  given = {"opening": get_effective_opening_balances(parsed)["balances"], "closing": parsed["closingBalances"], **file}
  return books_match_file_previous_year(differences, **given, mappings=mappings)


def two_years(*records: str) -> str:
  return "\n".join(["#FLAGGA 0", "#SIETYP 4", "#RAR 0 20190101 20191231", "#RAR -1 20180101 20181231", *records])


class TestBooksMatchFilePreviousYear:
  def test_is_true_when_the_books_open_on_the_previous_closing_everywhere(self) -> None:
    assert match(DIFFERENCES) is True

  def test_is_false_when_the_books_differ_from_it_on_a_differing_account(self) -> None:
    assert match([DIFFERENCES[0], row("2990", -1500, -900)]) is False

  def test_counts_the_accounts_where_the_books_equal_the_files_opening(self) -> None:
    # On 2990 the books open on the file's #IB, which is not its #UB -1.
    assert match([DIFFERENCES[0]]) is False

  def test_is_false_without_a_previous_closing_or_a_difference(self) -> None:
    assert match(DIFFERENCES, closing=[]) is False
    assert match([]) is False

  def test_a_previous_closing_on_unmapped_accounts_only_closes_the_books_accounts_at_zero(self) -> None:
    records = ("#UB -1 1999 5.00", "#IB 0 1930 100.00")
    assert match([row("1930", 100, 0)], two_years(*records), identity("1930")) is True
    assert match([row("1930", 100, 40)], two_years(*records), identity("1930")) is False

  def test_is_false_when_only_equity_differs(self) -> None:
    """A program that moves 2019 into 2010 in the new year's #IB (enskild firma)."""
    records = ("#UB -1 1930 5000.00", "#UB -1 2010 -3000.00", "#UB -1 2019 -2000.00", "#IB 0 1930 5000.00", "#IB 0 2010 -5000.00")
    moved = [row("2010", -5000, -3000), row("2019", 0, -2000)]
    assert match(moved, two_years(*records), identity("1930", "2010", "2019")) is False

  def test_counts_a_sub_account_outside_the_bas_reference(self) -> None:
    records = ("#UB -1 1931 5000.00", "#UB -1 2081 -5000.00", "#IB 0 1931 5500.00", "#IB 0 2081 -5500.00")
    edited = [row("1931", 5500, 5000), row("2081", -5500, -5000)]
    assert match(edited, two_years(*records), identity("1931", "2081")) is True


class TestCompareOpeningBalances:
  def test_reports_the_balance_sheet_accounts_that_differ_books_minus_file(self) -> None:
    file = file_opening_balance_by_account(balances(("1730", 700), ("1930", 5000), ("3001", 50)), MAPPINGS)
    books = {"1730": {"debit": 200, "credit": 0}, "1930": {"debit": 5000, "credit": 0}, "2440": {"debit": 0, "credit": 300}}
    assert compare_opening_balances(file, books) == [row("1730", 700, 200), row("2440", 0, -300)]

  def test_sums_the_sources_of_one_account_and_skips_the_unmapped(self) -> None:
    opening = [{"account": "1930", "amount": 100.1}, {"account": "1931", "amount": 0.2}, {"account": "1999", "amount": 9}, *balances(("1930", 7), year=-1)]
    assert file_opening_balance_by_account(opening, [mapping("1930", "1930"), mapping("1931", "1930"), mapping("1999", "")]) == {"1930": Decimal("100.3")}


class Books:
  """A company with the years 2019 and those given."""

  def __init__(self, session: AsyncSession, user_id: UUID, company_id: UUID, years: dict[int, UUID]) -> None:
    self.session, self.user_id, self.company_id, self.years = session, user_id, company_id, years

  async def post(self, day: date, source_type: str = "manual", **amounts: int) -> UUID:
    lines = [Line(account[1:], debit_amount=max(amount, 0), credit_amount=max(-amount, 0)) for account, amount in amounts.items()]
    seeded = Seeded(self.user_id, self.company_id, self.years[day.year])
    return await insert_posted_journal_entry(self.session, seeded, voucher_number=1, entry_date=day, source_type=source_type, lines=lines)

  async def first_year(self) -> None:
    await self.post(date(2018, 6, 1), a1730=200, a1930=5000, a2099=-4200, a2990=-1000)

  async def opening(self, accrued: int) -> UUID:
    """2019's own IB verifikat, linked to the year."""
    entry_id = await self.post(date(2019, 1, 1), "opening_balance", a1730=700, a1930=5000, a2099=-5700 + accrued, a2990=-accrued)
    await self.link(entry_id)
    return entry_id

  async def link(self, entry_id: UUID) -> None:
    await self.session.execute(
      text("UPDATE fiscal_periods SET opening_balance_entry_id = :e, opening_balances_set = true WHERE id = :p"), {"e": entry_id, "p": self.years[2019]}
    )

  async def diagnose(self, source: str = SECOND_YEAR, **options: Any) -> dict[str, Any] | None:
    return await diagnose_opening_balance_continuity(self.session, self.company_id, parse_sie_file(source), MAPPINGS, **options)


async def books(session: AsyncSession, *earlier: int) -> Books:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  years = {
    year: await insert_fiscal_period(session, user_id, company_id, period_start=date(year, 1, 1), period_end=date(year, 12, 31), name=str(year))
    for year in (*earlier, 2019)
  }
  return Books(session, user_id, company_id, years)


@pytest.fixture
def unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
  async def boom(*_args: Any) -> None:
    raise RuntimeError("boom")

  monkeypatch.setattr(continuity.reports, "get_opening_balances", boom)


@pytest.mark.asyncio
class TestDiagnoseOpeningBalanceContinuity:
  async def test_shows_where_the_carried_forward_balance_differs(self, session: AsyncSession) -> None:
    ledger = await books(session, 2018)
    await ledger.first_year()
    assert await ledger.diagnose() == {
      "carriedForward": True,
      "differences": DIFFERENCES,
      # The books carry the file's own #UB -1 forward: the file's #IB is off.
      "fileOpeningOff": True,
      "sourceEdits": EDITS,
      "missingYears": [],
      "noVouchers": False,
    }

  async def test_does_not_count_the_import_a_replacement_supersedes(self, session: AsyncSession) -> None:
    ledger = await books(session)
    entry_id = await ledger.post(date(2019, 3, 1), "import", a1930=100, a3001=-100)
    replaced = await session.scalar(text("SELECT import_batch_id FROM journal_entries WHERE id = :e"), {"e": entry_id})
    counted, uncounted = await ledger.diagnose(), await ledger.diagnose(replaces_import_id=str(replaced))
    assert counted is not None
    assert uncounted is not None
    assert (counted["carriedForward"], uncounted["carriedForward"]) == (True, False)

  async def test_only_explains_the_source_edits_without_earlier_activity(self, session: AsyncSession, unreadable: None) -> None:
    result = await (await books(session)).diagnose()
    assert result is not None
    assert (result["carriedForward"], result["differences"], result["sourceEdits"]) == (False, [], EDITS)

  async def test_names_a_year_missing_between_the_books_and_the_file(self, session: AsyncSession) -> None:
    ledger = await books(session, 2017)
    await session.execute(text("DELETE FROM fiscal_periods WHERE id = :p"), {"p": ledger.years[2019]})
    await ledger.post(date(2017, 6, 1), a1930=1, a2099=-1)
    result = await ledger.diagnose()
    assert result is not None
    assert result["missingYears"] == [{"from": "2018-01-01", "to": "2018-12-31"}]

  async def test_flags_an_ended_year_without_vouchers(self, session: AsyncSession) -> None:
    result = await (await books(session)).diagnose(SECOND_YEAR.split("\n#VER")[0])
    assert result is not None
    assert result["noVouchers"] is True

  async def test_a_booked_ib_equal_to_the_files_leaves_nothing_to_report(self, session: AsyncSession) -> None:
    """crm#1272: the year opens on its own IB verifikat, not on what earlier years carry."""
    ledger = await books(session, 2018)
    await ledger.first_year()
    entry_id = await ledger.opening(1500)
    result = await ledger.diagnose()
    assert result is not None
    assert (result["carriedForward"], result["bookedOpeningBalance"], result["differences"]) == (True, {"entryId": str(entry_id), "voucher": "A1"}, [])

  async def test_names_the_accounts_where_the_booked_ib_differs(self, session: AsyncSession) -> None:
    ledger = await books(session)
    await ledger.opening(1000)
    result = await ledger.diagnose()
    assert result is not None
    assert result["differences"] == [row("2099", -4200, -4700), row("2990", -1500, -1000)]

  async def test_does_not_compare_with_an_ib_the_replaced_import_booked(self, session: AsyncSession) -> None:
    ledger = await books(session)
    replaced = await insert_sie_import(session, ledger.company_id, ledger.user_id, job_state="completed", job_phase="finalize")
    entry_id = await ledger.opening(1500)
    await session.execute(text("ALTER TABLE journal_entries DISABLE TRIGGER USER"))
    await session.execute(
      text("UPDATE journal_entries SET import_batch_id = :i, source_ordinal = 0, source_content_hash = repeat('a', 64) WHERE id = :e"),
      {"i": replaced, "e": entry_id},
    )
    await session.execute(text("ALTER TABLE journal_entries ENABLE TRIGGER USER"))
    kept, result = await ledger.diagnose(), await ledger.diagnose(replaces_import_id=replaced)
    assert kept is not None
    assert "bookedOpeningBalance" in kept
    assert result is not None
    assert "bookedOpeningBalance" not in result
    assert result["carriedForward"] is False

  async def test_a_failed_read_returns_none(self, session: AsyncSession, unreadable: None) -> None:
    ledger = await books(session, 2018)
    await ledger.first_year()
    assert await ledger.diagnose() is None
    # The transaction goes on after a statement the database refused, too.
    assert await ledger.diagnose(replaces_import_id="not-an-id") is None
    assert await session.scalar(text("SELECT 1")) == 1


@pytest.mark.asyncio
class TestDiagnoseCarriedForwardDifferences:
  STORED = (*balances(("1730", 700), ("1930", 5000), ("2099", -4200), ("2990", -1500)), {"account": "bad", "amount": "x"})

  async def test_compares_the_stored_ib_with_the_books_after_the_import(self, session: AsyncSession) -> None:
    ledger = await books(session, 2018)
    await ledger.first_year()
    assert await diagnose_carried_forward_differences(session, ledger.company_id, "2019-01-01", list(self.STORED), MAPPINGS) == DIFFERENCES

  async def test_compares_with_the_years_own_ib_when_it_has_one(self, session: AsyncSession) -> None:
    ledger = await books(session, 2018)
    await ledger.first_year()
    await ledger.opening(1500)
    stored = list(self.STORED)
    assert await diagnose_carried_forward_differences(session, ledger.company_id, "2019-01-01", stored, MAPPINGS, ledger.years[2019]) == []

  async def test_a_failed_read_costs_the_notice_not_the_import(self, session: AsyncSession, unreadable: None) -> None:
    ledger = await books(session)
    assert await diagnose_carried_forward_differences(session, ledger.company_id, "2019-01-01", balances(("1930", 1)), MAPPINGS) == []


@pytest.mark.asyncio
class TestAppendOpeningBalanceDifferences:
  async def test_compares_with_what_the_year_opens_on(self, session: AsyncSession) -> None:
    ledger = await books(session, 2018)
    await ledger.first_year()
    given: Any = (session, ledger.company_id, ledger.years[2019], "2019-01-01", parse_sie_file(SECOND_YEAR), MAPPINGS)
    assert await append_opening_balance_differences(*given) == DIFFERENCES
    await ledger.opening(1500)
    assert await append_opening_balance_differences(*given) == []

  async def test_raises_on_a_failed_read(self, session: AsyncSession, unreadable: None) -> None:
    ledger = await books(session)
    with pytest.raises(RuntimeError, match="boom"):
      await append_opening_balance_differences(session, ledger.company_id, ledger.years[2019], "2019-01-01", parse_sie_file(SECOND_YEAR), MAPPINGS)


YEAR = {"start": "2019-01-01", "end": "2019-12-31"}
CARRIED = {"carriedForward": True, "differences": DIFFERENCES, "sourceEdits": [], "missingYears": [], "noVouchers": False}
BOOKED = {"bookedOpeningBalance": {"entryId": "je-ib", "voucher": "A1"}}


class TestTexts:
  def test_one_action_notice_with_the_count_and_the_summed_difference(self) -> None:
    warnings, notices = continuity_notices(DIFFERENCES, no_vouchers=None)
    assert notices == [{"code": "sie_ib_differs_from_file", "severity": "action", "params": {"count": 2, "amount": "1\xa0000,00\xa0kr"}}]
    assert "2 konton" in warnings[0]

  def test_nothing_when_the_file_and_the_books_agree(self) -> None:
    assert continuity_notices([], no_vouchers=None) == ([], [])

  def test_says_the_file_is_off_and_what_each_cause_means(self) -> None:
    """Whether the books' opening is the right one depends on why, which only the customer can tell: still an action."""
    warnings, notices = continuity_notices(DIFFERENCES, no_vouchers=None, file_opening_off=True)
    assert notices == [{"code": "sie_ib_file_differs_from_previous_year", "severity": "action", "params": {"count": 2, "amount": "1\xa0000,00\xa0kr"}}]
    [warning] = warnings
    assert "skiljer sig från filens egen utgående balans för föregående år på 2 konton" in warning
    assert "Bokföringens ingående balans stämmer med föregående års utgående balans i filen." in warning
    assert "Om föregående år ändrades efter att det gamla programmet skapade årets ingående balans" in warning
    assert (
      "Om den ingående balansen ändrades för hand i det gamla programmet finns den ändringen inte i "
      + "bokföringen; ska den med behöver den bokföras som en verifikation."
    ) in warning
    assert "Stäm av" not in warning

  def test_keeps_the_reconcile_advice_otherwise(self) -> None:
    warnings, notices = continuity_notices(DIFFERENCES, no_vouchers=None, file_opening_off=False)
    assert [notice["code"] for notice in notices] == ["sie_ib_differs_from_file"]
    assert "Stäm av mot källsystemet" in warnings[0]

  def test_names_the_side_before_the_import_too(self) -> None:
    [carried] = continuity_warnings({**CARRIED, "fileOpeningOff": True}, YEAR)
    assert "året öppnar på föregående års utgående balans" in carried
    # The file's IB is the subject: 1730 is 500 higher in the file than in the books.
    assert "det är filens ingående balans som avviker från den, på 1730 (500,00\xa0kr), 2990 (\u2212500,00\xa0kr)" in carried
    assert "finns den ändringen inte i bokföringen; ska den med behöver den bokföras som en verifikation." in carried
    assert "Stäm av" not in carried
    [booked] = continuity_warnings({**CARRIED, **BOOKED, "fileOpeningOff": True}, YEAR)
    assert "verifikation A1" in booked
    assert "det är filens ingående balans som avviker" in booked

  def test_says_the_year_opens_on_its_booked_ib(self) -> None:
    [line] = continuity_warnings({**CARRIED, **BOOKED}, YEAR)
    assert "verifikation A1" in line
    assert "1730" in line
    assert "föregående års utgående balans" not in line

  def test_warns_before_the_import_with_the_accounts_that_differ(self) -> None:
    lines = continuity_warnings({**CARRIED, "missingYears": [{"from": "2018-01-01", "to": "2018-12-31"}], "noVouchers": True}, YEAR)
    assert len(lines) == 3
    assert "2018-01-01 till 2018-12-31" in lines[0]
    assert "1730 (\u2212500,00\xa0kr)" in lines[1]
    assert "inga verifikationer" in lines[2]

  def test_explains_the_source_edits_when_the_files_ib_is_booked_and_names_five_accounts(self) -> None:
    edits = [edit(str(1910 + n), 0, 1) for n in range(7)]
    [line] = continuity_warnings({**CARRIED, "carriedForward": False, "differences": [], "sourceEdits": edits}, YEAR)
    assert "1914 (1,00\xa0kr) och 2 till: den har troligen ändrats för hand i källsystemet." in line
