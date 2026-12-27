"""Rows a summarised verifikat already holds, over the real bridge, booking guard and link doors (crm#1043 and PH 171,
__tests__/skattekonto-summarised-verifikat.test.ts and the cover and plan guards of skattekonto-booking-batch.test.ts).

The fetched Skatteverket history starts in April, and the whole year's skattekonto is one verifikat dated 31 December. The books agree
with Skatteverket, yet 45 events look missing from the ledger. Every figure is made up."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from api.reconciliation import skattekonto_reconciliation
from api.reconciliation.actions import MatchPairsResult, match_pairs, unmatch_link
from api.reconciliation.skattekonto_reconciliation import SkattekontoReconciliationResult, get_skattekonto_reconciliation_status
from api.skatteverket import skattekonto_ledger_guard as guard
from api.skatteverket.skattekonto_booking import SkattekontoBookingError
from api.tests.skatteverket.skattekonto_books import SkattekontoBooks, book, draft

pytestmark = pytest.mark.asyncio

TODAY = "2027-01-20"
MISSING = "Räntan saknas i samlingsverifikatet"
YEAR_NET = Decimal("37887.25")
YEAR_END = [
  ("1630", 600000, 0),
  ("1930", 0, 600000),
  ("1630", 0, 240000),
  ("2510", 240000, 0),
  ("1630", 0, "191500.50"),
  ("2650", "191500.50", 0),
  ("1630", 0, 130400),
  ("2710", 130400, 0),
  ("1630", 0, "212.25"),
  ("8423", "212.25", 0),
]


@dataclass(frozen=True)
class Event:
  id: str
  date: str
  text: str
  amount: Decimal


def uuid_of(n: int) -> str:
  return f"00000000-0000-4000-8000-{n:012d}"


def _events() -> list[Event]:
  """Five a month from 2 April to 28 December. January to March are in the verifikat but were never fetched."""
  events = []
  for month in range(4, 13):
    days = ["02", "12", "14", "20", "26"] if month == 4 else ["03", "12", "14", "20", "28"]
    kinds = [
      ("Inbetalning bokförd", Decimal(50000)),
      ("Debiterad preliminärskatt", Decimal(-20000)),
      ("Moms", Decimal("-15958.25")),
      ("Arbetsgivaravgift", Decimal("-10866.50")),
      ("Kostnadsränta", Decimal("-17.75") - month),
    ]
    events += [Event(uuid_of(month * 10 + i), f"2026-{month:02d}-{day}", text, amount) for i, (day, (text, amount)) in enumerate(zip(days, kinds, strict=True))]
  return events


EVENTS = _events()
IDS = [event.id for event in EVENTS]
EVENTS_TOTAL = sum((event.amount for event in EVENTS), Decimal(0))
BEFORE_HISTORY = YEAR_NET - EVENTS_TOTAL
"""What the verifikat holds beyond the fetched events: January to March."""
INTEREST = EVENTS[4]


class World:
  def __init__(self, books: SkattekontoBooks) -> None:
    self.books = books

  async def event(self, event: Event) -> None:
    await self.books.row(event.amount, event.text, on=event.date, row_id=event.id)

  async def bridge(self) -> SkattekontoReconciliationResult:
    result = await get_skattekonto_reconciliation_status(self.books.session, self.books.seeded.company_id, today=TODAY)
    assert result
    return result

  async def match(self, *, dry_run: bool = False, **input_: Any) -> MatchPairsResult:
    seeded = self.books.seeded
    result = await match_pairs(self.books.session, seeded.company_id, seeded.user_id, "skattekonto", input_, dry_run=dry_run)
    assert result
    return result

  async def refused(self, row_id: str, **options: Any) -> SkattekontoBookingError:
    before = await self.books.entry_count()
    with pytest.raises(SkattekontoBookingError) as refused:
      await draft(self.books, row_id, **options)
    assert await self.books.entry_count() == before
    return refused.value


class SummarisedYear(World):
  verifikat: str

  async def seed(self) -> None:
    # The books agree with Skatteverket: the saldo is what 1630 says.
    await self.books.saldo(YEAR_NET, at=TODAY)
    for event in EVENTS:
      await self.event(event)
    self.verifikat = await self.books.verifikat(*YEAR_END, on="2026-12-31", source_type="import", description="Skattekonto 2026")

  async def link(self, ids: list[str], **options: Any) -> MatchPairsResult:
    return await self.match(pairs=[{"external_ids": ids, "journal_entry_ids": [self.verifikat], "allow_remainder": True}], **options)

  async def linked(self) -> list[str]:
    return [row_id for row_id in IDS if await self.books.linked(row_id) == self.verifikat]

  async def later(self) -> Event:
    """A row after the date the cover stands at."""
    event = Event(uuid_of(999), "2027-01-12", "Intäktsränta", Decimal(12))
    await self.event(event)
    await self.books.saldo(YEAR_NET + event.amount, at=TODAY)
    await self.books.verifikat(("1930", 1, 0), ("3001", 0, 1), on="2027-01-02")
    return event


@pytest_asyncio.fixture
async def year(books: SkattekontoBooks) -> SummarisedYear:
  year = SummarisedYear(books)
  await year.seed()
  return year


@pytest.fixture
def holding_reads(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  """The account of every bridge computation a booking makes."""
  accounts: list[Any] = []
  find = guard.find_ledger_holding

  async def counted(session: Any, company_id: Any, account: str | None = None) -> Any:
    accounts.append(account)
    return await find(session, company_id, account)

  monkeypatch.setattr(guard, "find_ledger_holding", counted)
  return accounts


class TestSummarisedYear:
  async def test_the_books_agree_with_45_events_on_one_side_and_the_verifikat_on_the_other(self, year: SummarisedYear) -> None:
    result = await year.bridge()
    status, skattekonto = result.status, result.status["skattekonto"]
    assert len(EVENTS) == 45
    assert (status["external_balance"], status["ledger_balance"], status["difference"], status["unexplained_difference"]) == (YEAR_NET, YEAR_NET, 0, 0)
    assert skattekonto["history_start"] == "2026-04-02"
    assert status["counts"] == {"proposed": 0, "unmatched_external": 45, "unmatched_ledger": 1, "matched": 0, "ignored": 0}
    [verifikat] = result.items["unmatched_ledger"]
    assert (verifikat["item_id"], verifikat["amount"]) == (year.verifikat, YEAR_NET)
    # The 45 events and the opening difference are the verifikat's net on 1630.
    assert skattekonto["opening_difference"] == BEFORE_HISTORY
    covered = skattekonto["covered"]
    assert (covered["through_date"], covered["kind"], covered["event_count"]) == ("2026-12-31", "ledger_agrees", 45)
    assert covered["journal_entry_ids"] == [year.verifikat]
    assert all(item["covered_by_ledger"] is True for item in result.items["unmatched_external"])

  async def test_booking_all_45_books_nothing(self, year: SummarisedYear, holding_reads: list[Any]) -> None:
    results = await book(year.books, *IDS)
    assert {result.get("error_code") for result in results} == {"LEDGER_COVER_EXISTS"}
    message = results[0]["error_message"]
    assert "Händelsen ser redan ut att vara bokförd" in message
    assert "Konto 1630 stämmer redan med Skatteverket per 2026-12-31" in message
    assert "B1 (2026-12-31)" in message
    assert "Koppla händelserna till verifikatet i stället för att bokföra dem en gång till" in message
    assert "Matcha manuellt" in message
    assert (results[0]["ledger_cover"]["event_count"], results[0]["ledger_cover"]["entry_count"]) == (45, 1)
    # One bridge computation for the whole batch.
    assert holding_reads == ["1630"]
    assert (await year.books.entry_count(), await year.linked()) == (1, [])
    assert (await year.bridge()).status["ledger_balance"] == YEAR_NET

  async def test_one_row_is_refused_the_same_way_and_booked_only_for_a_reason(self, year: SummarisedYear) -> None:
    refusal = await year.refused(INTEREST.id)
    assert refusal.code == "LEDGER_COVER_EXISTS"
    entry = {"journal_entry_id": year.verifikat, "voucher_series": "B", "voucher_number": 1, "entry_date": "2026-12-31"}
    assert refusal.holders == {
      "ledger_cover": {
        "account_number": "1630",
        "through_date": "2026-12-31",
        "kind": "ledger_agrees",
        "event_count": 45,
        "event_total": EVENTS_TOTAL,
        "entries": [{**entry, "description": "Skattekonto 2026", "status": "posted", "open_amount": YEAR_NET}],
        "entry_count": 1,
      }
    }
    assert (await year.refused(INTEREST.id, duplicate_reason=" ")).code == "LEDGER_COVER_EXISTS"

    [result] = await book(year.books, INTEREST.id, allow_duplicate_ids=[INTEREST.id], duplicate_reason=MISSING)
    notes = (await year.books.entry(result["journal_entry_id"]))["notes"]
    assert f"Bokförd trots att bokföringen redan innehåller händelsen (B1). Skäl: {MISSING}" in notes
    # And 1630 no longer agrees.
    after = (await year.bridge()).status
    assert (after["ledger_balance"], after["difference"]) == (YEAR_NET + INTEREST.amount, -INTEREST.amount)

  async def test_linking_them_needs_the_flag_and_leaves_the_months_before(self, year: SummarisedYear) -> None:
    before = (await year.bridge()).status
    refused = await year.match(pairs=[{"external_ids": IDS, "journal_entry_ids": [year.verifikat]}])
    assert refused.applied == []
    assert refused.skipped[0]["code"] == "PAIR_NOT_CLOSED"
    assert "Verifikatets rader på 1630 motsvarar inte summan av de valda händelserna." in refused.skipped[0]["message"]
    assert "allow_remainder" in refused.skipped[0]["message"]
    assert await year.linked() == []

    preview = await year.link(IDS, dry_run=True)
    assert await year.linked() == []
    linked = await year.link(IDS)
    for result in (preview, linked):
      assert (result.skipped, len(result.applied)) == ([], 45)
      assert {(applied["via"], applied["remainder_amount"]) for applied in result.applied} == {("partial", BEFORE_HISTORY)}
    assert await year.linked() == IDS
    # Only the rows' pointer changed.
    assert await year.books.entry_count() == 1

    after = await year.bridge()
    for figure in ("unexplained_difference", "difference", "ledger_balance"):
      assert after.status[figure] == before[figure]
    assert after.status["skattekonto"]["opening_difference"] == before["skattekonto"]["opening_difference"] == BEFORE_HISTORY
    assert after.status["counts"] == {"proposed": 0, "unmatched_external": 0, "unmatched_ledger": 1, "matched": 45, "ignored": 0}
    [remainder] = after.items["unmatched_ledger"]
    assert (remainder["item_id"], remainder["amount"]) == (year.verifikat, BEFORE_HISTORY)
    assert remainder["partially_linked"] == {"entry_amount": YEAR_NET, "linked_amount": EVENTS_TOTAL, "linked_count": 45}
    assert after.status["skattekonto"]["covered"] is None
    assert after.items["unmatched_external"] == []

  async def test_a_new_event_after_the_link_books_as_ever(self, year: SummarisedYear) -> None:
    await year.link(IDS)
    fresh = await year.later()
    open_ = await year.bridge()
    assert (open_.status["difference"], open_.status["unexplained_difference"], open_.status["skattekonto"]["covered"]) == (12, 0, None)
    [item] = open_.items["unmatched_external"]
    assert item["item_id"] == fresh.id
    assert "covered_by_ledger" not in item

    [result] = await book(year.books, fresh.id)
    assert result["ok"], result
    closed = await year.bridge()
    assert (closed.status["difference"], closed.status["unexplained_difference"]) == (0, 0)
    assert closed.status["counts"] == {"proposed": 0, "unmatched_external": 0, "unmatched_ledger": 1, "matched": 46, "ignored": 0}
    assert closed.items["unmatched_ledger"][0]["amount"] == BEFORE_HISTORY

  async def test_unlinking_restores_the_first_picture(self, year: SummarisedYear) -> None:
    before = await year.bridge()
    await year.link(IDS)
    for row_id in IDS:
      await unmatch_link(year.books.session, year.books.seeded.company_id, year.books.seeded.user_id, "skattekonto", row_id)
    after = await year.bridge()
    assert await year.linked() == []
    for part in ("counts", "bridge", "unexplained_difference", "skattekonto"):
      assert after.status[part] == before.status[part]
    assert after.items["unmatched_ledger"] == before.items["unmatched_ledger"]
    assert after.cover == before.cover

  async def test_linking_some_first_still_refuses_the_rest(self, year: SummarisedYear) -> None:
    first, rest = IDS[:20], IDS[20:]
    assert len((await year.link(first)).applied) == 20
    partly = await year.bridge()
    assert partly.status["unexplained_difference"] == 0
    assert partly.status["counts"] == {"proposed": 0, "unmatched_external": 25, "unmatched_ledger": 1, "matched": 20, "ignored": 0}
    assert partly.items["unmatched_ledger"][0]["amount"] == YEAR_NET - sum(event.amount for event in EVENTS[:20])

    results = await book(year.books, *rest)
    assert [result.get("error_code") for result in results] == ["LEDGER_COVER_EXISTS"] * 25
    second = await year.link(rest)
    assert len(second.applied) == 25
    assert second.applied[0]["remainder_amount"] == BEFORE_HISTORY
    assert (await year.bridge()).items["unmatched_ledger"][0]["amount"] == BEFORE_HISTORY


class TestCoverGuard:
  async def test_a_batch_books_the_later_and_the_overridden_rows(self, year: SummarisedYear, holding_reads: list[Any]) -> None:
    fresh = await year.later()
    covered, overridden = EVENTS[9].id, INTEREST.id
    results = await book(year.books, covered, overridden, fresh.id, allow_duplicate_ids=[overridden], duplicate_reason=MISSING)
    assert [result.get("error_code") for result in results] == ["LEDGER_COVER_EXISTS", None, None]
    assert holding_reads == ["1630"]

  async def test_an_overridden_batch_still_reads_what_it_overrode(self, year: SummarisedYear, holding_reads: list[Any]) -> None:
    [result] = await book(year.books, INTEREST.id, allow_duplicate_ids=[INTEREST.id], duplicate_reason=MISSING)
    assert holding_reads == ["1630"]
    assert f"(B1). Skäl: {MISSING}" in (await year.books.entry(result["journal_entry_id"]))["notes"]

  async def test_a_company_without_an_unlinked_verifikat_books_as_ever(self, books: SkattekontoBooks, holding_reads: list[Any]) -> None:
    results = await book(books, await books.row(3), await books.row(-100, "Kostnadsränta"))
    assert all(result["ok"] for result in results)
    assert holding_reads == ["1630"]

  async def test_a_twin_answers_before_the_bridge(self, year: SummarisedYear, holding_reads: list[Any]) -> None:
    await year.books.verifikat(("8423", -INTEREST.amount, 0), ("1630", 0, -INTEREST.amount), on=INTEREST.date)
    assert (await year.refused(INTEREST.id)).code == "LEDGER_TWIN_EXISTS"
    assert (await draft(year.books, INTEREST.id, duplicate_reason=MISSING))["status"] == "draft"
    assert holding_reads == []

  async def test_a_kommande_row_is_in_no_saldo_yet(self, year: SummarisedYear, holding_reads: list[Any]) -> None:
    row_id = await year.books.row(3, on="2026-06-12", status="upcoming")
    assert (await draft(year.books, row_id))["status"] == "draft"
    assert holding_reads == []

  async def test_a_ledger_that_cannot_be_read_books_nothing(self, year: SummarisedYear, monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing(*_: Any) -> None:
      raise RuntimeError("statement timeout")

    monkeypatch.setattr(skattekonto_reconciliation, "_fetch_ledger_entries", failing)
    unreadable = "Kunde inte kontrollera om händelsen redan finns i bokföringen"
    with pytest.raises(RuntimeError, match=unreadable):
      await draft(year.books, INTEREST.id)
    with pytest.raises(RuntimeError, match=unreadable):
      await book(year.books, INTEREST.id)
    assert await year.books.entry_count() == 1


SEPTEMBER = Event(uuid_of(1), "2026-09-14", "Kostnadsränta", Decimal(-300))
NOVEMBER = [Event(uuid_of(2), "2026-11-20", "Kostnadsränta", Decimal(-100)), Event(uuid_of(3), "2026-11-26", "Debiterad preliminärskatt", Decimal(-5000))]
ABSENT = Event(uuid_of(4), "2026-12-12", "Kostnadsränta", Decimal(-50))
"""No verifikat holds it."""


class Months(World):
  """The previous system booked one verifikat a month, and Skatteverket posted October's events in November."""

  september: str
  october: str

  async def seed(self) -> None:
    await self.books.saldo(-5450, at=TODAY)
    for event in (SEPTEMBER, *NOVEMBER, ABSENT):
      await self.event(event)
    self.september = await self.books.verifikat(("8423", 300, 0), ("1630", 0, 300), on="2026-09-30", number=9, source_type="import")
    lines = [("2510", 5000, 0), ("8423", 100, 0), ("1630", 0, 5100)]
    self.october = await self.books.verifikat(*lines, on="2026-10-31", number=10, source_type="import")


@pytest_asyncio.fixture
async def months(books: SkattekontoBooks) -> Months:
  months = Months(books)
  await months.seed()
  return months


class TestMonthlyVerifikat:
  async def test_the_plan_gives_november_to_october_though_the_cover_stops_before(self, months: Months) -> None:
    result = await months.bridge()
    assert result.status["unexplained_difference"] == 0
    assert result.cover
    assert (result.cover["through_date"], result.cover["event_ids"]) == ("2026-09-30", [SEPTEMBER.id])
    proposed = [item["item_id"] for item in result.items["proposed"] if item["proposal"]["journal_entry_id"] == months.october]
    assert proposed == [event.id for event in NOVEMBER]

  async def test_a_november_row_is_refused_with_the_verifikat_that_holds_it(self, months: Months) -> None:
    refusal = await months.refused(NOVEMBER[0].id)
    assert refusal.code == "LEDGER_COVER_EXISTS"
    assert "Händelsen finns redan i bokföringen: verifikat B10 (2026-10-31) på konto 1630" in refusal.message
    assert "den här händelsen och en annan obokförd händelse" in refusal.message
    assert "Koppla föreslagna" in refusal.message
    cover = refusal.holders["ledger_cover"]
    assert (cover["kind"], cover["event_count"], cover["event_total"], cover["entry_count"]) == ("planned_link", 2, -5100, 1)
    assert cover["event_ids"] == [event.id for event in NOVEMBER]
    assert cover["through_date"] == "2026-11-26"
    assert cover["entries"][0]["journal_entry_id"] == months.october

  async def test_a_reason_books_it_and_names_the_monthly_verifikat(self, months: Months) -> None:
    entry = await months.books.entry((await draft(months.books, NOVEMBER[0].id, duplicate_reason=MISSING))["id"])
    assert entry["notes"].endswith(f"Bokförd trots att bokföringen redan innehåller händelsen (B10). Skäl: {MISSING}")

  async def test_a_batch_books_only_the_row_that_is_missing(self, months: Months, holding_reads: list[Any]) -> None:
    results = await book(months.books, SEPTEMBER.id, *(event.id for event in NOVEMBER), ABSENT.id)
    assert [result.get("error_code") for result in results] == ["LEDGER_COVER_EXISTS"] * 3 + [None]
    assert results[1]["ledger_cover"]["entries"][0]["journal_entry_id"] == months.october
    assert holding_reads == ["1630"]
    after = (await months.bridge()).status
    assert (after["ledger_balance"], after["difference"]) == (-5450, 0)

  async def test_linking_the_proposals_settles_them_without_a_verifikat(self, months: Months) -> None:
    linked = await months.match(use_proposals=True)
    assert sorted(applied["external_id"] for applied in linked.applied) == [SEPTEMBER.id, *(event.id for event in NOVEMBER)]
    assert await months.books.entry_count() == 2
    assert (await months.bridge()).status["counts"] == {"proposed": 0, "unmatched_external": 1, "unmatched_ledger": 0, "matched": 3, "ignored": 0}
