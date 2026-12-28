"""Several Skatteverket rows against one verifikat (__tests__/skattekonto-match-combined.test.ts): the AGI voucher that books avdragen
skatt and arbetsgivaravgift as one 1630 credit (crm#128), a payment and the debit it paid in one voucher (crm#104), a day of both signs
booked net (crm#1004), and rows posted on different days (crm#1147). A voucher an imported mirror voucher reverses is never a target."""

from decimal import Decimal

import pytest
from api.skatteverket.skattekonto_match import MatchCandidate, OpenRow, SkattekontoMatchError, combined_match_window, group_match_window
from api.tests.skatteverket.matching import STORNO_CHECK, LedgerLine, Matching, watch_windows
from api.tests.skatteverket.skattekonto_books import Amount


def named(text: str, on: str = "2026-06-12") -> OpenRow:
  return OpenRow("", on, Decimal(-1), text)


class TestWindows:
  @pytest.mark.parametrize(
    ("texts", "from_"),
    [
      (("Avdragen skatt maj 2026", "Arbetsgivaravgift maj 2026"), "2026-05-01"),
      (("Avdragen skatt maj 2026", "Arbetsgivaravgift april 2026"), "2026-05-29"),
      (("Debiterad preliminärskatt",), "2026-05-29"),
    ],
  )
  def test_a_combined_match_reaches_back_to_a_shared_agi_period(self, texts: tuple[str, ...], from_: str) -> None:
    assert combined_match_window("2026-06-12", [named(text) for text in texts]) == (from_, "2026-06-26")

  def test_a_group_of_one_day_has_the_combined_window(self) -> None:
    rows = [named("Avdragen skatt maj 2026"), named("Arbetsgivaravgift maj 2026")]
    assert group_match_window(rows) == combined_match_window("2026-06-12", rows) == ("2026-05-01", "2026-06-26")

  def test_a_group_runs_from_14_days_before_the_earliest_to_14_after_the_latest(self) -> None:
    assert group_match_window([named("Debiterad avgift", "2026-09-16"), named("Debiterad skatt", "2026-09-14")]) == ("2026-08-31", "2026-09-30")

  def test_a_group_reaches_back_to_the_month_every_row_names(self) -> None:
    rows = [named("Avdragen skatt augusti 2026", "2026-09-14"), named("Arbetsgivaravgift augusti 2026", "2026-09-16")]
    assert group_match_window(rows) == ("2026-08-01", "2026-09-30")


JULY = "2026-07-13"
A157: tuple[LedgerLine, ...] = (("1630", 0, 12225), ("2710", 4521, 0), ("2731", 7704, 0))


@pytest.mark.asyncio
class TestCombined:
  async def agi_rows(self, matching: Matching, tax: str = "Avdragen skatt juni 2026", fee: str = "Arbetsgivaravgift juni 2026") -> list[OpenRow]:
    return [await matching.row("tax", -4521, tax, on=JULY), await matching.row("fee", -7704, fee, on=JULY)]

  async def vouchers(self, matching: Matching) -> None:
    """A157 books both events. A177 books the fee again, and the imported A178 takes it back."""
    await matching.entry("a157", *A157, on=JULY, number=157)
    await matching.entry("a177", ("1630", 0, 7704), ("2940", 7704, 0), on=JULY, number=177)
    await matching.entry("a178", ("1630", 7704, 0), ("2940", 0, 7704), on=JULY, number=178, description="Korrigering av ver.nr. A177")

  async def test_proposes_the_agi_voucher_for_both_events_and_never_the_reversed_one(self, matching: Matching) -> None:
    rows = await self.agi_rows(matching)
    await self.vouchers(matching)
    found = await matching.suggestions(*rows)
    assert {name: (matching.entry_name(c), matching.companions(c)) for name, c in found.items()} == {"tax": ("a157", ["fee"]), "fee": ("a157", ["tax"])}
    assert found["fee"].combined_total == 12225

  async def test_bridges_a_31_day_gap_through_the_declaration_month(self, matching: Matching, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
      await matching.row("tax", -16223, "Avdragen skatt maj 2026", on="2026-06-12"),
      await matching.row("fee", -23414, "Arbetsgivaravgift maj 2026", on="2026-06-12"),
    ]
    await matching.entry("a121", ("1630", 0, 39637), ("2710", 16223, 0), ("2731", 23414, 0), on="2026-05-12")
    windows = watch_windows(monkeypatch)
    assert await matching.proposed(*rows) == {"tax": "a121", "fee": "a121"}
    assert windows == [("2026-05-01", "2026-06-26")]

  async def test_does_not_bridge_it_for_rows_naming_no_period(self, matching: Matching) -> None:
    rows = [await matching.row(name, belopp, "Debiterad preliminärskatt", on="2026-06-12") for name, belopp in (("x1", -1000), ("x2", -2000))]
    await matching.entry("a121", ("1630", 0, 3000), ("2510", 3000, 0), on="2026-05-12")
    assert await matching.proposed(*rows) == {}

  async def test_proposes_nothing_when_two_vouchers_carry_the_sum(self, matching: Matching) -> None:
    rows = await self.agi_rows(matching, "Skatt", "Avgift")
    await matching.entry("a157", *A157, on=JULY)
    await matching.entry("a158", *A157, on="2026-07-14")
    assert await matching.proposed(*rows) == {}

  async def test_never_takes_a_verifikat_a_single_row_was_proposed(self, matching: Matching) -> None:
    rows = [*await self.agi_rows(matching), await matching.row("whole", -12225, "Skatt", on="2026-07-14")]
    await matching.entry("a157", *A157, on=JULY)
    assert await matching.proposed(*rows) == {"whole": "a157"}

  async def test_answers_nothing_when_the_storno_check_cannot_be_read(self, matching: Matching) -> None:
    _, fee = await self.agi_rows(matching)
    await matching.entry("a177", ("1630", 0, 7704), ("2940", 7704, 0), on=JULY)
    async with matching.failing(STORNO_CHECK):
      assert await matching.answer(fee) is None

  async def test_the_dialog_lists_the_voucher_with_its_companion_and_hides_the_storno_pair(self, matching: Matching) -> None:
    tax, _ = await self.agi_rows(matching)
    await self.vouchers(matching)
    [candidate] = await matching.candidates(tax)
    assert (matching.entry_name(candidate), matching.companions(candidate), candidate.combined_total) == ("a157", ["fee"], 12225)

  async def test_the_dialog_lists_a_voucher_linked_to_the_payment_for_the_debit_it_also_books(self, matching: Matching) -> None:
    """crm#104."""
    debit = await matching.row("debit", -10000, "Debiterad preliminärskatt", on="2026-03-12")
    await matching.entry("pay", ("1630", 10000, 0), ("1630", 0, 10000), ("1930", 0, 10000), ("2518", 10000, 0), on="2026-03-12")
    await matching.row("payment", 10000, on="2026-03-12", linked_to="pay")
    [candidate] = await matching.candidates(debit)
    assert (matching.entry_name(candidate), candidate.joins_linked_count) == ("pay", 1)

  async def test_links_the_whole_group(self, matching: Matching) -> None:
    tax, fee = await self.agi_rows(matching)
    await matching.entry("a157", *A157, on=JULY)
    await matching.match(tax, "a157", fee)
    assert [await matching.link_of(row) for row in (tax, fee)] == ["a157", "a157"]

  async def test_refuses_a_group_that_does_not_settle_the_voucher(self, matching: Matching) -> None:
    tax, fee = await self.agi_rows(matching)
    await matching.entry("a177", ("1630", 0, 7704), ("2940", 7704, 0), on=JULY)
    with pytest.raises(SkattekontoMatchError) as refused:
      await matching.match(tax, "a177", fee)
    assert refused.value.code == "INVALID_CANDIDATE"
    assert [await matching.link_of(row) for row in (tax, fee)] == [None, None]


DAY = "2026-08-12"
PAY = ("pay", 20000, "Inbetalning bokförd 260811")
TAX = ("tax", -4521, "Avdragen skatt juli 2026")
FEE = ("fee", -7704, "Arbetsgivaravgift juli 2026")
NET: tuple[LedgerLine, ...] = (("1630", 7775, 0), ("2710", 4521, 0), ("2731", 7704, 0), ("1930", 0, 20000))
"""The day booked net: the bank payment and the AGI debits it covered."""


@pytest.mark.asyncio
class TestNetOfBothSigns:
  """crm#1004: the previous system booked a day's events of both signs as one net 1630 line."""

  async def rows(self, matching: Matching, *rows: tuple[str, Amount, str], on: str = DAY) -> list[OpenRow]:
    return [await matching.row(name, belopp, text, on=on) for name, belopp, text in rows]

  async def test_proposes_the_net_voucher_for_a_payment_and_the_debits_it_paid(self, matching: Matching) -> None:
    rows = await self.rows(matching, PAY, TAX, FEE)
    await matching.entry("net", *NET, on=DAY)
    found = await matching.suggestions(*rows)
    assert {name: matching.entry_name(c) for name, c in found.items()} == {"pay": "net", "tax": "net", "fee": "net"}
    assert matching.companions(found["tax"]) == ["fee", "pay"]
    assert found["pay"].combined_total == 7775

  @pytest.mark.parametrize(
    ("lines", "settles"),
    [
      ((("1630", 0, "3234.56"), ("2512", "61234.56", 0), ("2518", 0, 58000)), True),
      ((("1630", "3234.56", 0), ("2512", 0, "3234.56")), False),
      ((("1630", 0, "3234.55"), ("2512", "3234.55", 0)), False),
    ],
    ids=["exact", "other side", "one ore off"],
  )
  async def test_settles_only_the_exact_net_on_its_side(self, matching: Matching, lines: tuple[LedgerLine, ...], settles: bool) -> None:
    final = ("final", "-61234.56", "Slutlig skatt")
    credited = ("credited", 58000, "Tillgodoförd debiterad preliminärskatt")
    rows = await self.rows(matching, final, credited, on="2026-06-08")
    await matching.entry("v", *lines, on="2026-06-08")
    found = await matching.suggestions(*rows)
    assert {name: (matching.entry_name(c), c.combined_total) for name, c in found.items()} == (
      dict.fromkeys(("final", "credited"), ("v", Decimal("3234.56"))) if settles else {}
    )

  async def test_the_dialog_and_the_booking_guard_list_it_for_every_row(self, matching: Matching) -> None:
    rows = await self.rows(matching, PAY, TAX, FEE)
    await matching.entry("net", *NET, on=DAY)
    [candidate] = await matching.candidates(rows[1])
    assert (matching.entry_name(candidate), matching.companions(candidate), candidate.combined_total) == ("net", ["fee", "pay"], 7775)
    twins = await matching.twins(*rows)
    assert {name: matching.companions(found[0]) for name, found in twins.items()} == {"pay": ["fee", "tax"], "tax": ["fee", "pay"], "fee": ["pay", "tax"]}

  async def test_a_part_that_nets_to_zero_never_joins(self, matching: Matching) -> None:
    """A payment net of one debit, next to a beslut that reverses a fee: the pair moves nothing on 1630."""
    fee_out, fee_back = ("fee out", -1250, "Förseningsavgift"), ("fee back", 1250, "Beslut förseningsavgift")
    rows = await self.rows(matching, ("part pay", 12000, "Inbetalning bokförd 260811"), TAX, fee_out, fee_back)
    await matching.entry("part net", ("1630", 7479, 0), ("2710", 4521, 0), ("1930", 0, 12000), on=DAY)
    found = await matching.suggestions(*rows)
    assert {name: (matching.entry_name(c), matching.companions(c)) for name, c in found.items()} == {
      "part pay": ("part net", ["tax"]),
      "tax": ("part net", ["part pay"]),
    }
    assert [matching.companions(c) for c in await matching.candidates(rows[1])] == [["part pay"]]
    assert await matching.candidates(rows[2]) == []

  async def test_a_same_sign_group_goes_first_and_the_zero_sum_pair_gets_nothing(self, matching: Matching) -> None:
    paid, debited = ("paid", 10000, "Inbetalning bokförd 260811"), ("debited", -10000, "Debiterad preliminärskatt")
    rows = await self.rows(matching, TAX, FEE, paid, debited)
    await matching.entry("agi", *A157, on=DAY)
    found = await matching.suggestions(*rows)
    assert {name: (matching.entry_name(c), matching.companions(c)) for name, c in found.items()} == {"tax": ("agi", ["fee"]), "fee": ("agi", ["tax"])}

  async def test_two_groups_that_share_a_row_propose_nothing(self, matching: Matching) -> None:
    """One inbetalning that paid two debits, booked as one bank payment per debit."""
    debit_a, debit_b = ("debit a", -13000, "Debiterad preliminärskatt"), ("debit b", -18000, "Moms juni 2026")
    split, first, second = await self.rows(matching, ("split", 31000, "Inbetalning bokförd 260811"), debit_a, debit_b)
    for name, amount in (("payment a", 13000), ("payment b", 18000)):
      await matching.entry(name, ("1630", amount, 0), ("1930", 0, amount), on=DAY)
    assert await matching.proposed(split, first, second) == {}
    assert await matching.candidates(first) == []
    assert await matching.candidates(split) == []

  async def test_a_row_that_settles_a_verifikat_alone_stays_out(self, matching: Matching) -> None:
    """Two bank payments carry the inbetalning alone: ambiguous, so not proposed, but booked separately and no part of the net."""
    rows = await self.rows(matching, PAY, TAX, FEE)
    await matching.entry("net", *NET, on=DAY)
    for name, on in (("bank 1", DAY), ("bank 2", "2026-08-13")):
      await matching.entry(name, ("1630", 20000, 0), ("1930", 0, 20000), on=on)
    assert await matching.proposed(*rows) == {}
    assert await matching.candidates(rows[1]) == []

  async def test_links_the_group_to_the_net_voucher_and_refuses_the_other_side(self, matching: Matching) -> None:
    pay, tax, fee = await self.rows(matching, PAY, TAX, FEE)
    await matching.entry("other side", ("1630", 0, 7775), ("8423", 7775, 0), on=DAY)
    with pytest.raises(SkattekontoMatchError) as refused:
      await matching.match(tax, "other side", fee, pay)
    assert refused.value.code == "INVALID_CANDIDATE"
    await matching.entry("net", *NET, on=DAY)
    await matching.match(tax, "net", fee, pay)
    assert [await matching.link_of(row) for row in (pay, tax, fee)] == ["net", "net", "net"]


SEPT_14 = "2026-09-14"
PAYROLL: tuple[LedgerLine, ...] = (("1630", 12225, 0), ("1630", 0, 12225), ("1930", 0, 12225), ("2710", 4521, 0), ("2731", 7704, 0))
"""The payment into the skattekonto and the debitering it paid: 1630 nets to zero."""


@pytest.mark.asyncio
class TestOneRowOfAGroup:
  """crm#1147: an imported payroll voucher books the bank payment and the debitering it paid together, while Skatteverket posts the
  debitering as two rows, sometimes days apart. Searched from one of the two rows."""

  async def tax(self, matching: Matching, text: str = "Avdragen skatt augusti 2026") -> OpenRow:
    return await matching.row("tax", -4521, text, on=SEPT_14)

  async def fee(
    self, matching: Matching, on: str = "2026-09-16", *, name: str = "fee", belopp: Amount = -7704, text: str = "Arbetsgivaravgift augusti 2026"
  ) -> OpenRow:
    return await matching.row(name, belopp, text, on=on)

  async def payroll(self, matching: Matching, *linked: Amount, on: str = SEPT_14) -> None:
    await matching.entry("payroll", *PAYROLL, on=on)
    for number, belopp in enumerate(linked):
      await matching.row(f"linked {number}", belopp, on=SEPT_14, linked_to="payroll")

  def found(self, matching: Matching, candidates: list[MatchCandidate]) -> list[tuple[str, list[str], int]]:
    assert all(candidate.combined_total == 12225 for candidate in candidates)
    return [(matching.entry_name(c), matching.companions(c), c.joins_linked_count) for c in candidates]

  async def test_finds_the_voucher_from_either_row_on_different_dates(self, matching: Matching) -> None:
    tax, fee = await self.tax(matching), await self.fee(matching)
    await self.payroll(matching)
    from_tax = await matching.candidates(tax)
    assert self.found(matching, from_tax) == [("payroll", ["fee"], 0)]
    assert from_tax[0].combined_with[0].transaktionsdatum == "2026-09-16"
    assert "joins_linked_count" not in from_tax[0].as_dict()
    assert self.found(matching, await matching.candidates(fee)) == [("payroll", ["tax"], 0)]

  async def test_finds_it_when_the_payment_is_already_linked(self, matching: Matching) -> None:
    tax, _ = await self.tax(matching), await self.fee(matching, SEPT_14)
    await self.payroll(matching, 12225)
    assert self.found(matching, await matching.candidates(tax)) == [("payroll", ["fee"], 1)]

  async def test_finds_it_with_the_payment_linked_and_the_rows_on_different_dates(self, matching: Matching) -> None:
    _, fee = await self.tax(matching), await self.fee(matching)
    await self.payroll(matching, 12225)
    assert self.found(matching, await matching.candidates(fee)) == [("payroll", ["tax"], 1)]

  @pytest.mark.parametrize("linked", [(), (12225,)], ids=["unlinked", "payment linked"])
  async def test_one_ore_off_is_no_match(self, matching: Matching, linked: tuple[int, ...]) -> None:
    tax, _ = await self.tax(matching), await self.fee(matching, belopp="-7704.01")
    await self.payroll(matching, *linked)
    assert await matching.candidates(tax) == []

  async def test_the_other_side_of_1630_is_no_match(self, matching: Matching) -> None:
    tax, _ = await self.tax(matching), await self.fee(matching)
    await matching.entry("other side", ("1630", 12225, 0), ("1930", 0, 12225), on=SEPT_14)
    assert await matching.candidates(tax) == []

  @pytest.mark.parametrize(("on", "found"), [("2026-08-30", False), ("2026-08-31", True), ("2026-09-28", True), ("2026-09-29", False)])
  async def test_reaches_for_rows_up_to_14_days_away(self, matching: Matching, on: str, found: bool) -> None:
    tax, _ = await self.tax(matching), await self.fee(matching, on)
    await self.payroll(matching)
    assert bool(await matching.candidates(tax)) is found

  async def test_borrows_only_booked_open_rows_and_reads_what_such_a_group_can_reach(self, matching: Matching, monkeypatch: pytest.MonkeyPatch) -> None:
    tax = await self.tax(matching)
    await matching.row("upcoming", -7704, on="2026-09-16", status="upcoming")
    await matching.row("ignored", -7704, on="2026-09-16", is_ignored=True)
    await matching.entry("elsewhere", ("1630", 0, 7704), ("2731", 7704, 0), on="2026-09-16")
    await matching.row("linked", -7704, on="2026-09-16", linked_to="elsewhere")
    await self.payroll(matching)
    windows = watch_windows(monkeypatch)
    assert await matching.candidates(tax) == []
    # Back to the row's AGI month, and 14 days past a row 14 days later.
    assert windows == [("2026-08-01", "2026-10-12")]

  async def test_both_rows_get_the_answer_when_the_voucher_is_far_from_one(self, matching: Matching) -> None:
    """2026-10-02 is 7 days after the later row and 18 after the tax row: inside the pair's window, as for a ticked selection of the two."""
    tax, fee = await self.tax(matching, "Debiterad skatt"), await self.fee(matching, "2026-09-25", text="Debiterad avgift")
    await self.payroll(matching, on="2026-10-02")
    assert self.found(matching, await matching.candidates(tax)) == [("payroll", ["fee"], 0)]
    assert self.found(matching, await matching.candidates(fee)) == [("payroll", ["tax"], 0)]

  async def test_alone_a_row_reaches_no_further_than_14_days(self, matching: Matching) -> None:
    tax = await self.tax(matching, "Debiterad skatt")
    await matching.entry("late", ("1630", 0, 4521), ("2710", 4521, 0), on="2026-10-02")
    assert await matching.candidates(tax) == []

  async def test_never_takes_a_voucher_outside_the_groups_window(self, matching: Matching) -> None:
    """15 days after the later row."""
    rows = await self.tax(matching, "Debiterad skatt"), await self.fee(matching, "2026-09-25", text="Debiterad avgift")
    await self.payroll(matching, on="2026-10-10")
    assert [await matching.candidates(row) for row in rows] == [[], []]

  @pytest.mark.parametrize("fee_on", [SEPT_14, "2026-09-16"])
  async def test_never_mistakes_this_months_rows_for_a_fully_linked_voucher(self, matching: Matching, fee_on: str) -> None:
    """Fixed salaries: last month's voucher carries the same amounts and is fully linked. With this month's rows the sum equals its 1630
    credit, but it has nothing left for them."""
    tax, _ = await self.tax(matching), await self.fee(matching, fee_on)
    await self.payroll(matching, 12225, -4521, -7704)
    assert await matching.candidates(tax) == []

  async def test_prefers_the_days_own_group(self, matching: Matching) -> None:
    await self.fee(matching)
    tax, _ = await self.tax(matching), await self.fee(matching, SEPT_14, name="fee same day")
    await self.payroll(matching)
    assert self.found(matching, await matching.candidates(tax)) == [("payroll", ["fee same day"], 0)]

  @pytest.mark.parametrize("order", [("far", "near"), ("near", "far")])
  async def test_takes_the_nearest_other_day_whatever_the_row_order(self, matching: Matching, order: tuple[str, str]) -> None:
    tax = await self.tax(matching)
    for name in order:
      await self.fee(matching, {"near": "2026-09-15", "far": "2026-09-10"}[name], name=name)
    await self.payroll(matching)
    assert self.found(matching, await matching.candidates(tax)) == [("payroll", ["near"], 0)]

  async def test_is_the_booking_guards_answer_too(self, matching: Matching) -> None:
    """Booking either row would put the debitering on 1630 twice."""
    rows = await self.tax(matching), await self.fee(matching)
    await self.payroll(matching, 12225)
    twins = await matching.twins(*rows)
    assert {name: self.found(matching, found) for name, found in twins.items()} == {"tax": [("payroll", ["fee"], 1)], "fee": [("payroll", ["tax"], 1)]}

  async def test_links_the_rows_to_the_voucher_that_carries_the_payment(self, matching: Matching) -> None:
    tax, fee = await self.tax(matching), await self.fee(matching)
    await self.payroll(matching, 12225)
    await matching.match(tax, "payroll", fee)
    assert [await matching.link_of(row) for row in (tax, fee)] == ["payroll", "payroll"]
