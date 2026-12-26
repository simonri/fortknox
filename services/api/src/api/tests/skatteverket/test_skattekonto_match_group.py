"""The verifikat a ticked selection settles together, whatever the rows' signs and dates (__tests__/skattekonto-match-group.test.ts), and
the matcher on an account with many verifikat and links (skattekonto-match-many-candidates.test.ts)."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.skatteverket.skattekonto_match import OpenRow, SkattekontoMatchError, find_group_match_candidates
from api.tests.skatteverket.matching import LINKED_ROWS, STORNO_CHECK, LedgerLine, Matching

DAY = "2026-04-04"
JAN_5 = "2026-01-05"


async def refusal(call: Any) -> str:
  with pytest.raises(SkattekontoMatchError) as refused:
    await call
  return refused.value.code


@pytest.mark.asyncio
class TestCandidates:
  async def pair(self, matching: Matching, on: str = JAN_5) -> list[OpenRow]:
    return [await matching.row("x", 500, on=on), await matching.row("y", 300, on=on)]

  @pytest.mark.parametrize(
    ("on", "amounts", "lines", "net"),
    [
      (DAY, (1000, -400), (("1630", 600, 0), ("8314", 0, 600)), 600),
      ("2026-12-05", (120000, -115000), (("1630", 5000, 0), ("2510", 0, 5000)), 5000),
    ],
    ids=["interest and its correction", "credited preliminary tax and final tax"],
  )
  async def test_finds_the_voucher_that_netted_them(
    self, matching: Matching, on: str, amounts: tuple[int, int], lines: tuple[LedgerLine, ...], net: int
  ) -> None:
    rows = [await matching.row(str(amount), amount, on=on) for amount in amounts]
    await matching.entry("net", *lines, on=on)
    await matching.entry("other", ("1630", 250, 0), ("8314", 0, 250), on=on)
    [candidate] = await matching.group(*rows)
    assert (matching.entry_name(candidate), candidate.matched_amount, candidate.matched_side) == ("net", net, "debit")
    assert not {"joins_linked_count", "combined_with", "matched_via_entry_total", "matched_via_agi_period"} & candidate.as_dict().keys()

  async def test_reads_from_14_days_before_the_first_row_to_14_after_the_last(self, matching: Matching) -> None:
    rows = [await matching.row("jan5", 500, on=JAN_5), await matching.row("jan20", 300, on="2026-01-20")]
    for on in ("2025-12-21", "2025-12-22", "2026-01-31", "2026-02-03", "2026-02-04"):
      await matching.entry(on, ("1630", 800, 0), ("8314", 0, 800), on=on)
    assert sorted(matching.entries(await matching.group(*rows))) == ["2025-12-22", "2026-01-31", "2026-02-03"]

  async def test_reaches_back_to_the_declaration_month_every_row_names(self, matching: Matching) -> None:
    rows = [
      await matching.row("tax", -16223, "Avdragen skatt maj 2026", on="2026-06-12"),
      await matching.row("fee", -23414, "Arbetsgivaravgift maj 2026", on="2026-06-12"),
    ]
    agi: tuple[LedgerLine, ...] = (("1630", 0, 39637), ("2710", 16223, 0), ("2731", 23414, 0))
    for on in ("2026-04-30", "2026-05-01", "2026-05-12"):
      await matching.entry(on, *agi, on=on)
    candidates = await matching.group(*rows)
    assert matching.entries(candidates) == ["2026-05-12", "2026-05-01"]
    assert {(c.matched_amount, c.matched_side) for c in candidates} == {(39637, "credit")}

  async def test_offers_nothing_but_the_exact_sum(self, matching: Matching) -> None:
    rows = await self.pair(matching)
    await matching.entry("close", ("1630", 799, 0), ("8314", 0, 799), on=JAN_5)
    assert await matching.group(*rows) == []

  async def test_reads_no_links_when_the_window_holds_no_verifikat(self, matching: Matching) -> None:
    rows = await self.pair(matching)
    async with matching.books.reads("skattekonto_transactions") as reads:
      assert await matching.group(*rows) == []
    assert len(reads) == 1

  async def test_joins_a_linked_voucher_the_whole_group_still_settles(self, matching: Matching) -> None:
    on = "2026-03-12"
    rows = [await matching.row("part 1", -2500, on=on), await matching.row("part 2", -3500, on=on)]
    await matching.entry("agi", ("1630", 0, 10000), ("2710", 4000, 0), ("2731", 6000, 0), on=on)
    await matching.row("linked", -4000, on=on, linked_to="agi")
    [candidate] = await matching.group(*rows)
    assert (matching.entry_name(candidate), candidate.joins_linked_count, candidate.matched_amount) == ("agi", 1, 6000)

  async def test_never_lists_a_voucher_an_imported_mirror_cancels(self, matching: Matching) -> None:
    on = "2026-07-13"
    rows = [await matching.row("p1", -4000, on=on), await matching.row("p2", -3704, on=on)]
    await matching.entry("a177", ("1630", 0, 7704), ("2940", 7704, 0), on=on, number=177)
    assert matching.entries(await matching.group(*rows)) == ["a177"]
    await matching.entry("a178", ("1630", 7704, 0), ("2940", 0, 7704), on=on, number=178, description="Korrigering av ver.nr. A177")
    assert await matching.group(*rows) == []

  async def test_orders_by_nearness_to_the_earliest_row_then_the_highest_number(self, matching: Matching) -> None:
    rows = await self.pair(matching)
    for name, on, number in (("later", "2026-01-10", 20), ("near low", "2026-01-04", 11), ("near high", "2026-01-06", 12)):
      await matching.entry(name, ("1630", 800, 0), ("8314", 0, 800), on=on, number=number)
    assert matching.entries(await matching.group(*rows)) == ["near high", "near low", "later"]

  async def test_raises_when_the_storno_check_cannot_be_read(self, matching: Matching) -> None:
    rows = await self.pair(matching)
    await matching.entry("net", ("1630", 800, 0), ("8314", 0, 800), on=JAN_5)
    async with matching.failing(STORNO_CHECK):
      with pytest.raises(RuntimeError, match="^Kunde inte söka kandidater"):
        await matching.group(*rows)


@pytest.mark.asyncio
class TestRefusals:
  @pytest.mark.parametrize("count", [1, 51])
  async def test_a_selection_of_the_wrong_size_before_any_read(self, matching: Matching, count: int) -> None:
    ids = [str(uuid4()) for _ in range(count)]
    async with matching.books.reads("skattekonto_transactions") as reads:
      assert await refusal(find_group_match_candidates(matching.session, matching.company_id, [*ids, ids[0]])) == "INVALID_CANDIDATE"
    assert reads == []

  @pytest.mark.parametrize(
    ("correction", "code"),
    [
      ({"linked_to": "held"}, "ALREADY_BOOKED"),
      ({"is_ignored": True}, "ROW_IGNORED"),
      ({"status": "upcoming"}, "INVALID_CANDIDATE"),
    ],
  )
  async def test_a_row_that_cannot_be_linked_before_the_ledger_is_read(self, matching: Matching, correction: dict[str, Any], code: str) -> None:
    await matching.entry("held", ("1630", 0, 400), ("8314", 400, 0), on=DAY)
    rows = [await matching.row("interest", 1000, on=DAY), await matching.row("correction", -400, on=DAY, **correction)]
    async with matching.books.reads("journal_entries") as reads:
      assert await refusal(matching.group(*rows)) == code
    assert reads == []

  async def test_a_row_the_company_does_not_have(self, matching: Matching) -> None:
    row = await matching.row("interest", 1000, on=DAY)
    call = find_group_match_candidates(matching.session, matching.company_id, [row.id, str(uuid4())])
    assert await refusal(call) == "TRANSACTION_NOT_FOUND"

  async def test_a_failed_row_read(self, matching: Matching) -> None:
    rows = [await matching.row("interest", 1000, on=DAY), await matching.row("correction", -400, on=DAY)]
    async with matching.failing("FROM skattekonto_transactions"):
      assert await refusal(matching.group(*rows)) == "TRANSACTION_NOT_FOUND"


@pytest.mark.asyncio
async def test_links_a_ticked_group_of_both_signs(matching: Matching) -> None:
  interest, correction = await matching.row("interest", 1000, on=DAY), await matching.row("correction", -400, on=DAY)
  await matching.entry("net", ("1630", 600, 0), ("8314", 0, 600), on=DAY)
  await matching.match(interest, "net", correction)
  assert [await matching.link_of(row) for row in (interest, correction)] == ["net", "net"]


@pytest.mark.asyncio
class TestManyVerifikat:
  """Accounted read the links by verifikat id in the URL, in slices of 100 ids and pages of 1000 rows. One query here."""

  async def busy_account(self, matching: Matching) -> OpenRow:
    """250 payments in the window, every one but the last linked to its row."""
    row = await matching.row("open", 5000, on="2026-08-12")
    for number in range(1, 251):
      await matching.entry(str(number), ("1630", 5000, 0), ("1930", 0, 5000), on="2026-08-11", number=number)
    await matching.books.execute(
      """
      INSERT INTO skattekonto_transactions (company_id, dedup_key, status, transaktionsdatum, transaktionstext, belopp_skatteverket, journal_entry_id)
      SELECT :c, id::text, 'booked', entry_date, 'Inbetalning bokförd', 5000, id FROM journal_entries WHERE company_id = :c AND voucher_number < 250
      """
    )
    return row

  async def test_proposes_the_one_still_free_and_nothing_when_the_links_cannot_be_read(self, matching: Matching) -> None:
    row = await self.busy_account(matching)
    assert await matching.proposed(row) == {"open": "250"}
    async with matching.failing(LINKED_ROWS):
      assert await matching.answer(row) is None

  async def test_reads_the_links_past_the_first_1000_rows(self, matching: Matching) -> None:
    on = "2026-08-11"
    rows = [await matching.row("a", 300, on="2026-08-12"), await matching.row("b", 200, on="2026-08-12")]
    fillers = [f"filler {number}" for number in range(20)]
    for name in ("free", "taken", *fillers):
      await matching.entry(name, ("1630", 500, 0), ("1930", 0, 500), on=on)
    await matching.books.execute(
      """
      INSERT INTO skattekonto_transactions (company_id, dedup_key, status, transaktionsdatum, transaktionstext, belopp_skatteverket, journal_entry_id)
      SELECT :c, entry || '-' || n, 'booked', DATE '2026-08-11', 'Inbetalning bokförd', 10, entry
        FROM unnest(CAST(:entries AS uuid[])) entry, generate_series(1, 50) n
      """,
      entries=[UUID(matching.ids[name]) for name in fillers],
    )
    # Sorts after the other thousand.
    await matching.books.row(500, on=on, row_id="ffffffff-0000-4000-8000-000000000001", journal_entry_id=UUID(matching.ids["taken"]))
    assert matching.entries(await matching.group(*rows)) == ["free"]
