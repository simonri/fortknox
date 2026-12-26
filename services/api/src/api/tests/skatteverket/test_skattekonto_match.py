"""One Skatteverket row against the verifikat that may already book it: the bulk matcher, the match dialog's list and its link
(__tests__/skattekonto-match, -match-agi, -match-one-to-one and -match-settled.test.ts)."""

from typing import Any
from uuid import uuid4

import pytest
from api.skatteverket.skattekonto_link import LINKED_ROWS_READ_FAILED
from api.skatteverket.skattekonto_match import OpenRow, SkattekontoMatchError, find_match_candidates, parse_agi_period
from api.tests.skatteverket.matching import SETTLEMENTS, LINKED_ROWS, LedgerLine, Matching

DAY = "2026-03-17"
BEFORE = "2026-03-16"


def paid_in(amount: int) -> tuple[LedgerLine, LedgerLine]:
  return ("1630", amount, 0), ("1930", 0, amount)


def drawn(amount: int) -> tuple[LedgerLine, LedgerLine]:
  return ("2510", amount, 0), ("1630", 0, amount)


async def refusal(call: Any) -> SkattekontoMatchError:
  with pytest.raises(SkattekontoMatchError) as refused:
    await call
  return refused.value


@pytest.mark.asyncio
class TestMatchCandidates:
  async def test_money_in_is_a_debit_on_1630(self, matching: Matching) -> None:
    row = await matching.row("row", 5000, on=DAY)
    await matching.entry("je-1", *paid_in(5000), on=BEFORE)
    await matching.entry("wrong side", *drawn(5000), on=BEFORE, number=9)
    [candidate] = await matching.candidates(row)
    assert (matching.entry_name(candidate), candidate.matched_amount, candidate.matched_side) == ("je-1", 5000, "debit")

  async def test_money_out_is_a_credit_on_1630(self, matching: Matching) -> None:
    row = await matching.row("row", -8333, "Debiterad F-skatt", on=DAY)
    await matching.entry("je-7", *drawn(8333), on=BEFORE)
    [candidate] = await matching.candidates(row)
    assert (candidate.matched_side, candidate.matched_amount) == ("credit", 8333)

  async def test_refuses_a_missing_row(self, matching: Matching) -> None:
    missing = find_match_candidates(matching.session, matching.company_id, str(uuid4()))
    assert (await refusal(missing)).code == "TRANSACTION_NOT_FOUND"

  async def test_refuses_a_linked_row_with_a_match_error(self, matching: Matching) -> None:
    await matching.entry("je-existing", *paid_in(5000), on=BEFORE)
    row = await matching.row("row", 5000, on=DAY, linked_to="je-existing")
    assert (await refusal(matching.candidates(row))).code == "ALREADY_BOOKED"

  async def test_leaves_out_an_entry_linked_to_another_row(self, matching: Matching) -> None:
    row = await matching.row("row", 5000, on=DAY)
    for name in ("je-1", "je-2"):
      await matching.entry(name, *paid_in(5000), on=BEFORE)
    await matching.row("other", 5000, on=DAY, linked_to="je-1")
    assert matching.entries(await matching.candidates(row)) == ["je-2"]

  async def test_is_empty_when_nothing_matches(self, matching: Matching) -> None:
    assert await matching.candidates(await matching.row("row", 5000, on=DAY)) == []

  async def test_lists_the_nearest_date_first(self, matching: Matching) -> None:
    row = await matching.row("row", 5000, on=DAY)
    for name, on in (("far", "2026-03-08"), ("close", BEFORE), ("mid", "2026-03-12")):
      await matching.entry(name, *paid_in(5000), on=on)
    assert matching.entries(await matching.candidates(row)) == ["close", "mid", "far"]

  async def test_the_agi_periods_verifikat_comes_before_a_nearer_one(self, matching: Matching) -> None:
    row = await matching.row("row", -12345, "Arbetsgivardeklaration 202605", on="2026-06-12")
    await matching.entry("close", *drawn(12345), on="2026-06-12")
    await matching.entry("agi", *drawn(12345), on="2026-06-05")
    await matching.salary_run(month=5, avgifter_entry_id="agi")
    candidates = await matching.candidates(row)
    assert [(matching.entry_name(c), c.matched_via_agi_period) for c in candidates] == [("agi", True), ("close", False)]


@pytest.mark.asyncio
class TestMatchToEntry:
  async def test_links_the_row(self, matching: Matching) -> None:
    row = await matching.row("row", 5000, on=DAY)
    await matching.entry("je-1", *paid_in(5000), on=BEFORE)
    await matching.match(row, "je-1")
    assert await matching.link_of(row) == "je-1"

  async def test_refuses_when_the_rows_on_the_verifikat_cannot_be_read(self, matching: Matching) -> None:
    """Read as "none linked", a verifikat another row already explains would take a second link (accounted#58)."""
    row = await matching.row("row", 5000, on=DAY)
    await matching.entry("je-1", *paid_in(5000), on=BEFORE)
    async with matching.failing("SELECT id, belopp_skatteverket FROM skattekonto_transactions"):
      with pytest.raises(RuntimeError, match=LINKED_ROWS_READ_FAILED):
        await matching.match(row, "je-1")
    assert await matching.link_of(row) is None

  async def test_refuses_a_missing_row(self, matching: Matching) -> None:
    await matching.entry("je-1", *paid_in(5000), on=BEFORE)
    unknown = OpenRow(str(uuid4()), DAY, (await matching.row("row", 5000, on=DAY)).belopp_skatteverket)
    assert (await refusal(matching.match(unknown, "je-1"))).code == "TRANSACTION_NOT_FOUND"

  async def test_refuses_a_linked_row(self, matching: Matching) -> None:
    for name in ("je-1", "je-other"):
      await matching.entry(name, *paid_in(5000), on=BEFORE)
    row = await matching.row("row", 5000, on=DAY, linked_to="je-other")
    assert (await refusal(matching.match(row, "je-1"))).code == "ALREADY_BOOKED"
    assert await matching.link_of(row) == "je-other"

  async def test_refuses_an_ignored_row_before_reading_the_verifikat(self, matching: Matching) -> None:
    row = await matching.row("row", 5000, on=DAY, is_ignored=True)
    await matching.entry("je-1", *paid_in(5000), on=BEFORE)
    async with matching.books.reads("journal_entries") as reads:
      refused = await refusal(matching.match(row, "je-1"))
    assert (refused.code, refused.message) == ("ROW_IGNORED", "Transaktionen är ignorerad. Återställ den innan du bokför.")
    assert reads == []
    assert await matching.link_of(row) is None

  async def test_refuses_a_missing_verifikat(self, matching: Matching) -> None:
    row = await matching.row("row", 5000, on=DAY)
    assert (await refusal(matching.match(row, str(uuid4())))).code == "ENTRY_NOT_FOUND"

  async def test_refuses_a_verifikat_without_a_matching_line(self, matching: Matching) -> None:
    row = await matching.row("row", 5000, on=DAY)
    await matching.entry("wrong side", *drawn(5000), on=BEFORE)
    refused = await refusal(matching.match(row, "wrong side"))
    assert (refused.code, refused.message) == ("INVALID_CANDIDATE", "Verifikatet saknar en matchande rad på 1630.")

  async def test_refuses_a_reversed_verifikat(self, matching: Matching) -> None:
    row = await matching.row("row", 5000, on=DAY)
    await matching.entry("je-1", *paid_in(5000), on=BEFORE)
    await matching.reverse("je-1", *((account, credit, debit) for account, debit, credit in paid_in(5000)), on=BEFORE)
    refused = await refusal(matching.match(row, "je-1"))
    assert (refused.code, refused.message) == ("INVALID_CANDIDATE", "Verifikatet är makulerat och kan inte matchas.")

  async def test_refuses_a_verifikat_another_row_holds(self, matching: Matching) -> None:
    row = await matching.row("row", 5000, on=DAY)
    await matching.entry("je-1", *paid_in(5000), on=BEFORE)
    await matching.row("skv-other", 5000, on=DAY, linked_to="je-1")
    assert (await refusal(matching.match(row, "je-1"))).code == "ENTRY_ALREADY_LINKED"


@pytest.mark.asyncio
class TestSuggestions:
  async def test_proposes_the_only_candidate(self, matching: Matching) -> None:
    row = await matching.row("row", 5000, on=DAY)
    await matching.entry("unique", *paid_in(5000), on=BEFORE)
    await matching.entry("other amount", *paid_in(9999), on=BEFORE)
    assert await matching.proposed(row) == {"row": "unique"}

  async def test_answers_nothing_when_the_linked_rows_cannot_be_read(self, matching: Matching) -> None:
    row = await matching.row("row", 5000, on=DAY)
    await matching.entry("unique", *paid_in(5000), on=BEFORE)
    async with matching.failing(LINKED_ROWS):
      assert await matching.answer(row) is None

  async def test_proposes_nothing_for_two_candidates(self, matching: Matching) -> None:
    row = await matching.row("row", 5000, on=DAY)
    for name, on in (("je-a", "2026-03-15"), ("je-b", BEFORE)):
      await matching.entry(name, *paid_in(5000), on=on)
    assert await matching.proposed(row) == {}

  async def test_proposes_nothing_for_no_candidate(self, matching: Matching) -> None:
    assert await matching.proposed(await matching.row("row", 5000, on=DAY)) == {}

  async def test_skips_a_row_that_is_already_linked(self, matching: Matching) -> None:
    await matching.entry("held", *paid_in(5000), on=BEFORE)
    row = await matching.row("row", 5000, on=DAY, linked_to="held")
    await matching.entry("free", *paid_in(5000), on=BEFORE)
    assert await matching.proposed(row) == {}

  @pytest.mark.parametrize(("on", "found"), [("2026-02-25", False), ("2026-03-02", False), ("2026-03-03", True), ("2026-03-31", True), ("2026-04-01", False)])
  async def test_reaches_14_days_either_way(self, matching: Matching, on: str, found: bool) -> None:
    row = await matching.row("row", 5000, on=DAY)
    # Rows of other days widen what the batch reads, never what this row may take.
    others = [await matching.row("early", 1, on="2026-02-20"), await matching.row("late", 1, on="2026-04-10")]
    await matching.entry("je", *paid_in(5000), on=on)
    assert ("row" in await matching.proposed(row, *others)) is found

  async def test_leaves_out_an_entry_linked_to_another_row(self, matching: Matching) -> None:
    row = await matching.row("row", 5000, on=DAY)
    await matching.entry("linked", *paid_in(5000), on=BEFORE)
    await matching.row("other", 5000, on=DAY, linked_to="linked")
    assert await matching.proposed(row) == {}

  async def test_money_out_never_takes_a_debit(self, matching: Matching) -> None:
    row = await matching.row("row", -8333, on=DAY)
    await matching.entry("wrong side", *paid_in(8333), on=BEFORE)
    assert await matching.proposed(row) == {}

  async def test_reads_nothing_without_rows(self, matching: Matching) -> None:
    async with matching.books.reads("journal_entries") as reads:
      assert await matching.proposed() == {}
    assert reads == []


@pytest.mark.asyncio
class TestOneToOne:
  async def test_never_proposes_one_verifikat_to_two_rows(self, matching: Matching) -> None:
    rows = [await matching.row(name, 5000, on="2026-08-12") for name in ("r1", "r2")]
    await matching.entry("E1", *paid_in(5000), on="2026-08-11")
    assert await matching.proposed(*rows) == {"r1": "E1"}

  async def test_the_earlier_row_claims_the_only_candidate(self, matching: Matching) -> None:
    late = await matching.row("late", 5000, on="2026-08-19")
    early = await matching.row("early", 5000, on="2026-08-10")
    await matching.entry("E1", *paid_in(5000), on="2026-08-20")
    assert await matching.proposed(late, early) == {"early": "E1"}

  async def test_takes_a_verifikat_whose_lines_net_to_the_amount(self, matching: Matching) -> None:
    row = await matching.row("r1", 5000, on="2026-08-12")
    await matching.entry("E2", ("1630", 3000, 0), ("1630", 2000, 0), ("1930", 0, 5000), on="2026-08-11")
    found = (await matching.suggestions(row))["r1"]
    assert (matching.entry_name(found), found.matched_via_entry_total, found.matched_amount, found.matched_side) == ("E2", True, 5000, "debit")

  async def test_a_single_line_outranks_a_split_one(self, matching: Matching) -> None:
    row = await matching.row("r1", 5000, on="2026-08-12")
    await matching.entry("E1", *paid_in(5000), on="2026-08-11")
    await matching.entry("E2", ("1630", 3000, 0), ("1630", 2000, 0), ("1930", 0, 5000), on="2026-08-11")
    found = (await matching.suggestions(row))["r1"]
    assert (matching.entry_name(found), found.matched_via_entry_total) == ("E1", False)

  async def test_two_exact_candidates_stay_ambiguous(self, matching: Matching) -> None:
    row = await matching.row("r1", 5000, on="2026-08-12")
    for name in ("E1", "E2"):
      await matching.entry(name, *paid_in(5000), on="2026-08-11")
    assert await matching.proposed(row) == {}

  async def test_money_out_matches_the_credit(self, matching: Matching) -> None:
    row = await matching.row("r1", -5447, on="2026-08-12")
    await matching.entry("E1", *paid_in(5447), on="2026-08-10")
    await matching.entry("E2", ("2650", 5447, 0), ("1630", 0, 5447), on="2026-08-11")
    found = (await matching.suggestions(row))["r1"]
    assert (matching.entry_name(found), found.matched_side) == ("E2", "credit")


class TestAgiPeriod:
  @pytest.mark.parametrize(
    ("text", "period"),
    [
      ("Arbetsgivardeklaration 202605", (2026, 5)),
      ("arbetsgivardeklaration 2026-05", (2026, 5)),
      ("   ARBETSGIVARDEKLARATION 202611", (2026, 11)),
      ("AGI 202607 inbetalning", (2026, 7)),
      ("Arbetsgivaravgift januari 202601", (2026, 1)),
      ("Avdragen skatt maj 2026", (2026, 5)),
      ("Arbetsgivaravgift maj 2026", (2026, 5)),
      ("ARBETSGIVARAVGIFT December 2026", (2026, 12)),
      # The beslut's own six-digit date is no period; the month name is.
      ("Beslut 260703 arbetsgivaravgift mars 2026", (2026, 3)),
    ],
  )
  def test_reads_the_period(self, text: str, period: tuple[int, int]) -> None:
    assert parse_agi_period(text) == period

  @pytest.mark.parametrize(
    "text",
    [
      "Arbetsgivardeklaration",
      "Inbetalning bokförd 240412",
      "Moms 202605",
      "Arbetsgivardeklaration 202613",
      "Arbetsgivardeklaration 202600",
      "Arbetsgivardeklaration 199912",
      "Intäktsränta maj 2026",
      "Moms maj 2026",
    ],
  )
  def test_names_no_period(self, text: str) -> None:
    assert parse_agi_period(text) is None


@pytest.mark.asyncio
class TestAgiDisambiguation:
  async def declaration_row(self, matching: Matching, belopp: int) -> OpenRow:
    return await matching.row("row", belopp, "Arbetsgivardeklaration 202605", on="2026-06-12")

  async def test_picks_the_salary_runs_verifikat_of_two(self, matching: Matching) -> None:
    row = await self.declaration_row(matching, -12345)
    await matching.entry("other month", *drawn(12345), on="2026-06-10")
    await matching.entry("agi may", *drawn(12345), on="2026-06-12")
    await matching.salary_run(month=5, avgifter_entry_id="agi may")
    found = (await matching.suggestions(row))["row"]
    assert (matching.entry_name(found), found.matched_via_agi_period) == ("agi may", True)

  async def test_matches_on_the_amount_alone_without_a_declaration(self, matching: Matching) -> None:
    row = await self.declaration_row(matching, -9999)
    await matching.entry("unique", *drawn(9999), on="2026-06-12")
    found = (await matching.suggestions(row))["row"]
    assert (matching.entry_name(found), found.matched_via_agi_period) == ("unique", False)

  async def test_the_salary_runs_verifikat_must_carry_the_amount(self, matching: Matching) -> None:
    row = await self.declaration_row(matching, -5000)
    for name, on in (("je-a", "2026-06-12"), ("je-b", "2026-06-13")):
      await matching.entry(name, *drawn(5000), on=on)
    await matching.entry("other amount", *drawn(700), on="2026-06-12")
    await matching.salary_run(month=5, salary_entry_id="other amount")
    assert await matching.proposed(row) == {}


@pytest.mark.asyncio
class TestSettledVerifikat:
  """One event linked over two verifikat (crm#1183): the row of +29 points at the primary (+37), and its remainder is settled against a
  correction (-8). Read without the settlement both look open, and linking either would break it (issue #50)."""

  ON = "2025-04-23"

  async def primary(self, matching: Matching) -> None:
    await matching.entry("primary", ("1630", 37, 0), ("8314", 0, 37), on=self.ON, number=77)
    await matching.row("event", 29, "Korrigering", on=self.ON, linked_to="primary")

  async def correction(self, matching: Matching, account: str = "1630") -> None:
    await matching.entry("correction", (account, 0, 8), ("8314", 8, 0), on=self.ON, number=76)

  async def test_are_proposed_only_while_no_settlement_holds_them(self, matching: Matching) -> None:
    await self.primary(matching)
    await self.correction(matching)
    rows = [await matching.row("minus", -8, "Korrigering", on=self.ON), await matching.row("plus", 8, "Korrigering", on=self.ON)]
    open_ = {"minus": "correction", "plus": "primary"}
    assert await matching.proposed(*rows) == open_
    settlement = await matching.settle({"primary": 8, "correction": -8})
    assert await matching.proposed(*rows) == {}
    await matching.undo_settlement(settlement)
    assert await matching.proposed(*rows) == open_

  async def test_a_settlement_counts_on_its_own_account(self, matching: Matching) -> None:
    """2012, an enskild firma's skattekonto."""
    await self.correction(matching, "2012")
    await matching.entry("other", ("2012", 8, 0), ("8314", 0, 8), on="2025-05-20")
    row = await matching.row("minus", -8, "Korrigering", on=self.ON)
    await matching.settle({"correction": -8, "other": 8}, "1630")
    assert await matching.proposed(row, account="2012") == {"minus": "correction"}
    await matching.settle({"correction": -8, "other": 8}, "2012")
    assert await matching.proposed(row, account="2012") == {}

  async def test_nothing_is_proposed_when_the_settlements_cannot_be_read(self, matching: Matching) -> None:
    await self.correction(matching)
    row = await matching.row("minus", -8, "Korrigering", on=self.ON)
    async with matching.failing(SETTLEMENTS):
      assert await matching.answer(row) is None

  async def test_are_no_twins(self, matching: Matching) -> None:
    await self.primary(matching)
    await self.correction(matching)
    row = await matching.row("minus", -8, "Korrigering", on=self.ON)
    assert matching.entries((await matching.twins(row))["minus"]) == ["correction"]
    await matching.settle({"primary": 8, "correction": -8})
    assert await matching.twins(row) == {"minus": []}

  async def test_the_twin_search_raises_when_the_settlements_cannot_be_read(self, matching: Matching) -> None:
    await self.correction(matching)
    row = await matching.row("minus", -8, "Korrigering", on=self.ON)
    async with matching.failing(SETTLEMENTS):
      with pytest.raises(RuntimeError, match="Kunde inte söka kandidater"):
        await matching.twins(row)

  async def test_are_not_offered_to_a_ticked_selection(self, matching: Matching) -> None:
    await self.primary(matching)
    rows = [await matching.row("a", 5, "Korrigering", on=self.ON), await matching.row("b", 3, "Korrigering", on=self.ON)]
    assert matching.entries(await matching.group(*rows)) == ["primary"]
    await matching.settle({"primary": 8})
    assert await matching.group(*rows) == []
