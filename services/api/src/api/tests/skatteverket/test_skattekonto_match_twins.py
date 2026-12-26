"""Does the ledger already hold the row's event (__tests__/skattekonto-match-twins.test.ts)? A company migrates in by SIE, its 1630 events
as imported verifikat, and then connects the Skatteverket feed (accounted#1300)."""

from decimal import Decimal

import pytest
from api.skatteverket.skattekonto_ledger_guard import ledger_twin_message, ledger_twin_of
from api.skatteverket.skattekonto_match import OpenRow, cluster_probes_by_window, find_ledger_twin_candidates_for_ids
from api.tests.skatteverket.matching import LINKED_ROWS, LedgerLine, Matching, watch_windows

FEB_1 = "2026-02-01"


def interest(amount: int, account: str = "1630") -> tuple[LedgerLine, LedgerLine]:
  """Kostnadsränta: D 8423 / C 1630."""
  return (account, 0, amount), ("8423", amount, 0)


async def cost(matching: Matching, name: str, belopp: int = -1, text: str = "Kostnadsränta", *, on: str = FEB_1) -> OpenRow:
  return await matching.row(name, belopp, text, on=on)


@pytest.mark.asyncio
class TestTwins:
  async def test_answers_every_row_from_one_read_of_the_window(self, matching: Matching, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
      await cost(matching, "interest"),
      await matching.row("refund", 250, "Utbetalning", on="2026-02-03"),
      await matching.row("pay-in", 5794, on="2026-02-11"),
    ]
    await matching.entry("imp", *interest(1), on=FEB_1, number=185)
    await matching.entry("pay", ("1630", 5794, 0), ("1930", 0, 5794), on="2026-02-10")
    windows = watch_windows(monkeypatch)
    twins = await matching.twins(*rows)
    assert {name: matching.entries(found) for name, found in twins.items()} == {"interest": ["imp"], "refund": [], "pay-in": ["pay"]}
    [twin] = twins["interest"]
    assert (twin.voucher_number, twin.matched_side, twin.matched_amount) == (185, "credit", 1)
    assert len(windows) == 1

  async def test_a_verifikat_linked_to_another_row_is_none(self, matching: Matching) -> None:
    row = await cost(matching, "interest")
    await matching.entry("imp", *interest(1), on=FEB_1)
    await matching.row("earlier", -1, on=FEB_1, linked_to="imp")
    assert await matching.twins(row) == {"interest": []}

  async def test_a_verifikat_an_imported_storno_cancels_is_none(self, matching: Matching) -> None:
    row = await cost(matching, "interest")
    await matching.entry("imp", *interest(1), on=FEB_1, number=185)
    assert matching.entries((await matching.twins(row))["interest"]) == ["imp"]
    await matching.entry("correction", ("1630", 1, 0), ("8423", 0, 1), on=FEB_1, number=187, description="Korrigering av ver.nr. A185")
    assert await matching.twins(row) == {"interest": []}

  async def test_only_a_live_verifikat_counts(self, matching: Matching) -> None:
    """An abandoned booking keeps its lines as a cancelled draft."""
    row = await cost(matching, "interest")
    await matching.draft_entry("cancelled", *interest(1), on=FEB_1, status="cancelled")
    assert await matching.twins(row) == {"interest": []}
    await matching.draft_entry("draft", *interest(1), on=FEB_1)
    assert matching.entries((await matching.twins(row))["interest"]) == ["draft"]

  async def test_rows_three_months_apart_each_read_their_own_window(self, matching: Matching, monkeypatch: pytest.MonkeyPatch) -> None:
    april, january = await cost(matching, "apr", on="2026-04-06"), await cost(matching, "jan", on="2026-01-05")
    await cost(matching, "fee", -2, "Förseningsavgift", on="2026-04-06")
    await matching.entry("imp-jan", *interest(1), on="2026-01-05")
    await matching.entry("imp-apr", *interest(1), on="2026-04-06")
    await matching.entry("imp-apr-both", *interest(3), on="2026-04-06")
    windows = watch_windows(monkeypatch)
    twins = await matching.twins(april, january)
    # 28 days back: a row's group may hold a row 14 days earlier, whose verifikat may lie 14 days before that.
    assert [from_ for from_, _ in windows] == ["2025-12-08", "2026-03-09"]
    assert matching.entries(twins["jan"]) == ["imp-jan"]
    assert {matching.entry_name(c): matching.companions(c) for c in twins["apr"]} == {"imp-apr": [], "imp-apr-both": ["fee"]}

  async def test_never_reads_the_span_between_rows_years_apart(self, matching: Matching, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = await cost(matching, "old", on="2023-01-10"), await cost(matching, "new", on="2026-01-10")
    windows = watch_windows(monkeypatch)
    assert await matching.twins(*rows) == {"old": [], "new": []}
    assert windows == [("2022-12-13", "2023-02-07"), ("2025-12-13", "2026-02-07")]

  async def test_opposite_rows_of_the_day_never_crowd_out_a_companion(self, matching: Matching) -> None:
    """Ten refunds sort before the fee that completes the verifikat, and the pool holds ten."""
    row = await cost(matching, "interest")
    for number in range(10):
      await matching.row(f"refund {number}", 100 + number, "Utbetalning", on=FEB_1)
    await cost(matching, "fee", -2, "Förseningsavgift")
    await matching.entry("both", *interest(3), on=FEB_1)
    assert [matching.companions(c) for c in (await matching.twins(row))["interest"]] == [["fee"]]

  async def test_returns_both_verifikat_and_the_refusal_names_them(self, matching: Matching) -> None:
    """The previous system booked 5 kr twice, four days apart: too ambiguous to propose, so the booking must be refused."""
    row = await cost(matching, "five", -5)
    await matching.entry("first", *interest(5), on=FEB_1, number=185)
    await matching.entry("second", *interest(5), on="2026-02-05", number=186)
    twins = (await matching.twins(row))["five"]
    assert matching.entries(twins) == ["first", "second"]
    message = ledger_twin_message([ledger_twin_of(twin) for twin in twins], account="1630")
    assert "verifikat A185 (2026-02-01) och verifikat A186 (2026-02-05)" in message
    assert "Koppla raden till rätt verifikat" in message

  async def test_a_verifikat_the_row_settles_alone_is_listed_once(self, matching: Matching) -> None:
    """Together with the fee the row would settle its other line too."""
    row = await cost(matching, "interest", -5)
    await cost(matching, "fee", -3, "Förseningsavgift")
    await matching.entry("both", ("1630", 0, 5), ("1630", 0, 8), ("8423", 13, 0), on=FEB_1)
    assert [(matching.entry_name(c), matching.companions(c)) for c in (await matching.twins(row))["interest"]] == [("both", [])]

  async def test_an_empty_window_costs_one_read(self, matching: Matching) -> None:
    rows = await cost(matching, "a"), await cost(matching, "b", -8)
    async with matching.books.reads("journal_entries|journal_entry_lines|skattekonto_transactions") as reads:
      assert await matching.twins(*rows, account="1630") == {"a": [], "b": []}
    assert len(reads) == 1

  async def test_raises_when_the_links_cannot_be_read(self, matching: Matching) -> None:
    row = await cost(matching, "interest")
    await matching.entry("imp", *interest(1), on=FEB_1)
    async with matching.failing(LINKED_ROWS):
      with pytest.raises(RuntimeError, match="Kunde inte söka kandidater"):
        await matching.twins(row)

  async def test_finds_the_verifikat_on_2012_alone(self, matching: Matching) -> None:
    """An enskild firma whose imported books run the skattekonto on 2012."""
    row = await matching.row("pay-in", 3000, on="2026-02-13")
    await matching.entry("imp", ("2012", 3000, 0), ("1930", 0, 3000), on="2026-02-12")
    await matching.entry("on 1630", ("1630", 3000, 0), ("1930", 0, 3000), on="2026-02-13")
    twins = (await matching.twins(row, account="2012"))["pay-in"]
    assert matching.entries(twins) == ["imp"]
    assert "på konto 2012" in ledger_twin_message([ledger_twin_of(twin) for twin in twins], account="2012")


class TestClusters:
  def probe(self, name: str, on: str, text: str = "Kostnadsränta") -> OpenRow:
    return OpenRow(name, on, Decimal(-1), text)

  def test_groups_rows_whose_windows_lie_close_and_splits_the_rest(self) -> None:
    probes = [self.probe("mar", "2026-03-06"), self.probe("jan", "2026-01-05"), self.probe("feb", "2026-02-15"), self.probe("old", "2023-06-01")]
    assert [[row.id for row in cluster] for cluster in cluster_probes_by_window(probes)] == [["old"], ["jan", "feb", "mar"]]

  def test_reaches_back_to_the_agi_period(self) -> None:
    """ "Avdragen skatt maj 2026" drawn 2026-06-12 accepts a verifikat from 2026-05-01."""
    probes = [self.probe("april", "2026-03-20"), self.probe("agi", "2026-06-12", "Avdragen skatt maj 2026")]
    assert len(cluster_probes_by_window(probes)) == 1


@pytest.mark.asyncio
class TestTwinsForIds:
  async def test_searches_the_open_rows(self, matching: Matching) -> None:
    """A booked, ignored or unknown id is left out: the booking answers for it."""
    await matching.entry("held", ("1630", 0, 7), ("8423", 7, 0), on=FEB_1)
    row = await cost(matching, "interest")
    booked = await matching.row("booked", -7, on=FEB_1, linked_to="held")
    ignored = await matching.row("ignored", -1, on=FEB_1, is_ignored=True)
    await matching.entry("imp", *interest(1), on=FEB_1)
    found = await find_ledger_twin_candidates_for_ids(matching.session, matching.company_id, [row.id, booked.id, ignored.id])
    assert {matching.names[id_]: matching.entries(candidates) for id_, candidates in found.items()} == {"interest": ["imp"]}

  async def test_reads_nothing_for_no_ids(self, matching: Matching) -> None:
    async with matching.books.reads("journal_entries|skattekonto_transactions") as reads:
      assert await find_ledger_twin_candidates_for_ids(matching.session, matching.company_id, []) == {}
    assert reads == []


@pytest.mark.asyncio
class TestInterchangeableRows:
  async def rows(self, matching: Matching) -> list[OpenRow]:
    return [await cost(matching, "r1"), await cost(matching, "r2")]

  async def imported(self, matching: Matching, second_on: str = FEB_1) -> None:
    for name, on in (("imp-a", FEB_1), ("imp-b", second_on)):
      await matching.entry(name, *interest(1), on=on)

  async def test_two_identical_rows_take_two_identical_verifikat_one_each(self, matching: Matching) -> None:
    rows = await self.rows(matching)
    await self.imported(matching)
    first, second = sorted(("imp-a", "imp-b"), key=lambda name: matching.ids[name])
    assert await matching.proposed(*rows) == {"r1": first, "r2": second}

  async def test_also_when_the_verifikat_are_days_apart(self, matching: Matching) -> None:
    rows = await self.rows(matching)
    await self.imported(matching, "2026-02-04")
    assert await matching.proposed(*rows) == {"r1": "imp-a", "r2": "imp-b"}

  async def test_only_a_live_verifikat_is_proposed(self, matching: Matching) -> None:
    row = await cost(matching, "r1")
    await matching.draft_entry("cancelled", *interest(1), on=FEB_1, status="cancelled")
    assert await matching.proposed(row) == {}
    await matching.draft_entry("draft", *interest(1), on=FEB_1)
    assert await matching.proposed(row) == {"r1": "draft"}

  async def test_one_row_against_two_verifikat_stays_unproposed(self, matching: Matching) -> None:
    row = await cost(matching, "r1")
    await self.imported(matching, "2026-02-05")
    assert await matching.proposed(row) == {}

  async def test_two_rows_against_three_verifikat_stay_unproposed(self, matching: Matching) -> None:
    rows = await self.rows(matching)
    await self.imported(matching)
    await matching.entry("imp-c", *interest(1), on=FEB_1)
    assert await matching.proposed(*rows) == {}

  async def test_a_combined_proposal_goes_first(self, matching: Matching) -> None:
    rows = await self.rows(matching)
    await self.imported(matching)
    await matching.entry("both", *interest(2), on=FEB_1)
    found = await matching.suggestions(*rows)
    assert {name: (matching.entry_name(c), matching.companions(c)) for name, c in found.items()} == {"r1": ("both", ["r2"]), "r2": ("both", ["r1"])}

  async def test_rows_of_different_texts_are_not_interchangeable(self, matching: Matching) -> None:
    rows = await cost(matching, "r1"), await cost(matching, "r2", text="Förseningsavgift")
    await self.imported(matching)
    assert await matching.proposed(*rows) == {}

  async def test_nor_when_another_open_row_wants_one_of_the_verifikat(self, matching: Matching) -> None:
    rows = [*await self.rows(matching), await cost(matching, "r3", on="2026-02-04")]
    await self.imported(matching)
    assert await matching.proposed(*rows) == {}
