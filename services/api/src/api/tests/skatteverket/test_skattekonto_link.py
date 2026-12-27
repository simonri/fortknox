"""Port of src/lib/skatteverket/__tests__/skattekonto-link.test.ts: linking skattekonto rows to the verifikat that books them, on the
migrated database. The rule and its refusals over 6,000 links: parity/skatteverket/test_parity_skatteverket.py."""

from collections.abc import Awaitable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from api.skatteverket import skattekonto_link
from api.skatteverket.skattekonto_link import (
  Settles,
  SkattekontoLinkError,
  entry_settles_amount,
  evaluate_skattekonto_link,
  group_settles_entry,
  link_skattekonto_row,
  link_skattekonto_rows,
  set_skattekonto_row_ignored,
  skattekonto_entry_net,
  unlink_skattekonto_row,
)
from api.tests.fixtures.pg import scalar
from api.tests.skatteverket.matching import LedgerLine, Matching
from api.tests.skatteverket.skattekonto_books import Amount

DAY = "2026-03-17"
SUGGESTED = datetime(2026, 3, 18, tzinfo=UTC)
NAN = Decimal("NaN")
NO = Settles()

# Payments in 300 000, charges out 262 500.75: net +37 499.25 on 1630. No group of the rows we hold can settle it.
SUMMARISED: tuple[LedgerLine, ...] = (
  ("1630", 300000, 0),
  ("1630", 0, "180000.5"),
  ("1630", 0, "82500.25"),
  ("1930", 0, 300000),
  ("2510", "180000.5", 0),
  ("2650", "82500.25", 0),
)
PAID_IN: tuple[LedgerLine, ...] = (("1630", 5000, 0), ("1930", 0, 5000))
AGI: tuple[LedgerLine, ...] = (("1630", 0, 12225), ("2710", 4521, 0), ("2731", 7704, 0))
# A payment into the skattekonto and the debit it paid, in one voucher (crm#104).
PAID_AND_DRAWN: tuple[LedgerLine, ...] = (("1630", 10000, 0), ("1930", 0, 10000), ("1630", 0, 10000), ("2518", 10000, 0))


def as_lines(lines: Sequence[LedgerLine]) -> list[dict[str, Any]]:
  return [{"account_number": account, "debit_amount": Decimal(debit), "credit_amount": Decimal(credit)} for account, debit, credit in lines]


def debit(amount: Amount, account: str = "1630") -> LedgerLine:
  return account, amount, 0


def credit(amount: Amount, account: str = "1630") -> LedgerLine:
  return account, 0, amount


def one(belopp: Amount, *lines: LedgerLine, account: str = "1630") -> Settles:
  return entry_settles_amount(as_lines(lines), Decimal(belopp), account)


def group(belopps: Sequence[Amount], *lines: LedgerLine, account: str = "1630") -> Settles:
  return group_settles_entry(as_lines(lines), [Decimal(belopp) for belopp in belopps], account)


def judge(lines: Sequence[LedgerLine], linked: Sequence[Amount], new: Sequence[Amount], allow_remainder: bool = False) -> dict[str, Any]:
  amounts = [Decimal(amount) for amount in linked], [Decimal(amount) for amount in new]
  return evaluate_skattekonto_link(as_lines(lines), *amounts, allow_remainder=allow_remainder, account="1630")


def accepted(via: str, remainder: Amount) -> dict[str, Any]:
  return {"ok": True, "via": via, "remainder": Decimal(remainder), "reason": None}


def refused(reason: str, remainder: Amount, **more: str) -> dict[str, Any]:
  return {"ok": False, "via": None, "remainder": Decimal(remainder), "reason": reason, **more}


async def refusal(call: Awaitable[Any]) -> SkattekontoLinkError:
  with pytest.raises(SkattekontoLinkError) as error:
    await call
  return error.value


class Links:
  """The books' rows and verifikat by name, linked by name."""

  def __init__(self, matching: Matching) -> None:
    self.matching = matching
    self.session = matching.session
    self.company_id = matching.company_id

  async def row(self, name: str, belopp: Amount, **columns: Any) -> str:
    await self.matching.row(name, belopp, on=DAY, **columns)
    return self.matching.ids[name]

  async def rows(self, **belopps: Amount) -> None:
    for name, belopp in belopps.items():
      await self.row(name, belopp)

  async def entry(self, *lines: LedgerLine, name: str = "entry") -> None:
    await self.matching.entry(name, *lines, on=DAY)

  async def reversed(self, name: str, *lines: LedgerLine) -> None:
    await self.entry(*lines, name=name)
    await self.matching.reverse(name, *((account, credit, debit) for account, debit, credit in lines), on=DAY)

  def link_one(self, name: str = "row", entry: str = "entry", **options: Any) -> Awaitable[dict[str, Any]]:
    ids = self.matching.ids
    return link_skattekonto_row(self.session, self.company_id, ids.get(name, str(uuid4())), ids.get(entry, str(uuid4())), **options)

  def link(self, *names: str, **options: Any) -> Awaitable[dict[str, Any]]:
    ids = self.matching.ids
    return link_skattekonto_rows(self.session, self.company_id, [ids.get(name, str(uuid4())) for name in names], ids["entry"], **options)

  async def linked(self) -> dict[str, str]:
    """The linked rows' verifikat, by name."""
    names = self.matching.names
    held = {name: await self.matching.books.linked(id_) for id_, name in names.items()}
    return {name: names[entry_id] for name, entry_id in held.items() if entry_id}

  async def stored(self, name: str, column: str) -> Any:
    sql = f"SELECT {column} FROM skattekonto_transactions WHERE id = CAST(:id AS uuid)"
    return await scalar(self.session, sql, id=self.matching.ids[name])

  def meanwhile(self, monkeypatch: pytest.MonkeyPatch, reader: str, sql: str, name: str) -> None:
    """Another request's write to the row, landing right after `reader` read."""
    read = getattr(skattekonto_link, reader)

    async def read_then_write(*args: Any) -> Any:
      found = await read(*args)
      ids = self.matching.ids
      params = {"id": ids[name]} | ({"je": ids["other"]} if ":je" in sql else {})
      await self.matching.books.execute(f"UPDATE skattekonto_transactions SET {sql} WHERE company_id = :c AND id = CAST(:id AS uuid)", **params)
      return found

    monkeypatch.setattr(skattekonto_link, reader, read_then_write)


BOOKED_BY_ANOTHER = "journal_entry_id = CAST(:je AS uuid)"


@pytest.fixture
def links(matching: Matching) -> Links:
  return Links(matching)


class TestEntrySettlesAmount:
  def test_a_single_line_on_the_expected_side(self) -> None:
    assert one(5000, debit(5000)) == Settles("line")
    assert one(-5447, credit(5447)) == Settles("line")

  def test_the_entry_net_over_several_lines(self) -> None:
    assert one(5000, debit(3000), debit(2000), credit(5000, "1930")) == Settles("entry_total")

  def test_not_the_wrong_side_another_amount_or_another_account(self) -> None:
    assert one(5000, credit(5000)) == NO
    assert one(5000, debit(4999)) == NO
    assert one(5000, debit(5000, "1930")) == NO


class TestGroupSettlesEntry:
  def test_a_single_row_is_judged_alone(self) -> None:
    assert group([-5000], credit(5000)) == Settles("line")

  def test_a_combined_line_by_the_exact_sum_never_within_a_tolerance(self) -> None:
    assert group([-4521, -7704], *AGI) == Settles("line")
    assert group([-4521, "-7703.99"], credit(12225)) == NO
    assert group([4521, 7704], credit(12225)) == NO

  def test_a_net_zero_pair_onto_a_line_each_only_when_every_line_is_covered(self) -> None:
    assert group([10000, -10000], debit(10000), credit(10000)) == Settles("lines")
    assert group([10000, -10000], debit(10000), credit(10000), credit(50)) == NO
    assert group([10000, -10000], debit(10000), credit(9000)) == NO

  def test_several_rows_onto_several_lines(self) -> None:
    assert group([12225, -4521, -7704], debit(12225), credit(12225)) == Settles("lines")

  def test_a_net_line_from_rows_of_both_signs_on_the_side_of_the_net(self) -> None:
    """crm#1004"""
    assert group([20000, -4521, -7704], debit(7775), credit(20000, "1930")) == Settles("line")
    assert group(["-61234.56", 58000], credit("3234.56")) == Settles("line")
    assert group([20000, -4521, -7704], credit(7775)) == NO
    assert group([20000, -4521, -7704], debit("7775.01")) == NO

  def test_not_an_empty_group_or_an_unreadable_amount(self) -> None:
    assert group([], debit(5000)) == NO
    assert group([NAN, 5000], debit(5000)) == NO


@pytest.mark.asyncio
class TestLinkSkattekontoRow:
  async def test_links_an_open_row_and_clears_the_proposal(self, links: Links) -> None:
    await links.entry(*PAID_IN)
    ids = links.matching.ids
    await links.row("row", 5000, suggested_journal_entry_id=ids["entry"], suggested_at=SUGGESTED)
    result = await links.link_one()
    assert result == {"skattekonto_transaction_id": ids["row"], "journal_entry_id": ids["entry"], "via": "line", "remainder": 0}
    assert await links.linked() == {"row": "entry"}
    assert await links.stored("row", "suggested_journal_entry_id") is None
    assert await links.stored("row", "suggested_at") is None

  @pytest.mark.parametrize(
    ("code", "row"),
    [
      ("TRANSACTION_NOT_FOUND", None),
      ("ALREADY_BOOKED", {"linked_to": "other"}),
      ("ROW_IGNORED", {"is_ignored": True}),
      ("INVALID_CANDIDATE", {"status": "upcoming"}),
    ],
  )
  async def test_refuses_a_row_that_is_not_open(self, links: Links, code: str, row: dict[str, Any] | None) -> None:
    await links.entry(*PAID_IN)
    await links.entry(*PAID_IN, name="other")
    if row is not None:
      await links.row("row", 5000, **row)
    before = await links.linked()
    assert (await refusal(links.link_one())).code == code
    assert await links.linked() == before

  async def test_refuses_a_verifikat_that_is_missing_reversed_or_of_another_amount(self, links: Links) -> None:
    await links.row("row", 5000)
    await links.reversed("reversed", *PAID_IN)
    await links.entry(debit(4000), credit(4000, "1930"), name="other amount")
    codes = [(await refusal(links.link_one(entry=entry))).code for entry in ("missing", "reversed", "other amount")]
    assert codes == ["ENTRY_NOT_FOUND", "INVALID_CANDIDATE", "INVALID_CANDIDATE"]

  async def test_fails_closed_when_the_rows_already_on_the_verifikat_cannot_be_read(self, links: Links) -> None:
    """accounted#58"""
    await links.row("row", 5000)
    await links.entry(*PAID_IN)
    async with links.matching.failing("SELECT id, belopp_skatteverket FROM skattekonto_transactions"):
      with pytest.raises(RuntimeError, match="redan är kopplade till verifikatet") as failed:
        await links.link_one()
    assert not isinstance(failed.value, SkattekontoLinkError)
    assert await links.linked() == {}

  async def test_refuses_a_verifikat_another_row_already_settles(self, links: Links) -> None:
    await links.entry(*PAID_IN)
    await links.row("other row", 5000, linked_to="entry")
    await links.row("row", 5000)
    assert (await refusal(links.link_one())).code == "ENTRY_ALREADY_LINKED"

  async def test_links_the_second_event_of_a_voucher_already_linked_to_the_first(self, links: Links) -> None:
    """crm#104"""
    await links.entry(*PAID_AND_DRAWN)
    await links.row("payment", 10000, linked_to="entry")
    await links.row("row", -10000)
    result = await links.link_one()
    assert (result["via"], result["remainder"]) == ("lines", 0)
    assert await links.linked() == {"payment": "entry", "row": "entry"}

  async def test_reports_a_lost_race(self, links: Links, monkeypatch: pytest.MonkeyPatch) -> None:
    await links.row("row", 5000)
    await links.entry(*PAID_IN)
    await links.entry(*PAID_IN, name="other")
    links.meanwhile(monkeypatch, "read_linked_amounts", BOOKED_BY_ANOTHER, "row")
    assert (await refusal(links.link_one())).code == "LINK_RACE"
    assert await links.linked() == {"row": "other"}


@pytest.mark.asyncio
class TestUnlinkAndIgnore:
  async def test_unlinking_clears_the_pointer_and_reports_the_previous_verifikat(self, links: Links) -> None:
    await links.entry(*PAID_IN)
    row_id = await links.row("row", 5000, linked_to="entry")
    result = await unlink_skattekonto_row(links.session, links.company_id, row_id)
    assert result == {"skattekonto_transaction_id": row_id, "previous_journal_entry_id": links.matching.ids["entry"]}
    assert await links.linked() == {}

  async def test_refuses_to_unlink_an_unlinked_row(self, links: Links) -> None:
    row_id = await links.row("row", 5000)
    assert (await refusal(unlink_skattekonto_row(links.session, links.company_id, row_id))).code == "NOT_LINKED"

  async def test_refuses_to_ignore_a_linked_row(self, links: Links) -> None:
    await links.entry(*PAID_IN)
    row_id = await links.row("row", 5000, linked_to="entry")
    assert (await refusal(set_skattekonto_row_ignored(links.session, links.company_id, row_id, True))).code == "ALREADY_BOOKED"
    assert await links.stored("row", "is_ignored") is False

  async def test_ignoring_an_ignored_row_writes_nothing(self, links: Links) -> None:
    row_id = await links.row("row", 5000, is_ignored=True)
    async with links.matching.failing("UPDATE skattekonto_transactions"):
      result = await set_skattekonto_row_ignored(links.session, links.company_id, row_id, True)
    assert result == {"skattekonto_transaction_id": row_id, "is_ignored": True}

  async def test_refuses_to_ignore_when_a_booking_lands_after_the_read(self, links: Links, monkeypatch: pytest.MonkeyPatch) -> None:
    await links.entry(*PAID_IN, name="other")
    row_id = await links.row("row", 5000)
    links.meanwhile(monkeypatch, "_read_rows", BOOKED_BY_ANOTHER, "row")
    assert (await refusal(set_skattekonto_row_ignored(links.session, links.company_id, row_id, True))).code == "ALREADY_BOOKED"
    assert await links.stored("row", "is_ignored") is False

  async def test_ignoring_clears_the_proposal_too(self, links: Links) -> None:
    await links.entry(*PAID_IN)
    row_id = await links.row("row", 5000, suggested_journal_entry_id=links.matching.ids["entry"], suggested_at=SUGGESTED)
    await set_skattekonto_row_ignored(links.session, links.company_id, row_id, True)
    assert await links.stored("row", "is_ignored") is True
    assert await links.stored("row", "suggested_journal_entry_id") is None
    assert await links.stored("row", "suggested_at") is None


@pytest.mark.asyncio
class TestLinkSkattekontoRows:
  async def test_links_a_group_whose_sum_settles_the_verifikat(self, links: Links) -> None:
    await links.rows(a=3000, b=2000)
    await links.entry(*PAID_IN)
    ids = links.matching.ids
    result = await links.link("a", "b", "a")
    assert result == {"journal_entry_id": ids["entry"], "via": "line", "skattekonto_transaction_ids": [ids["a"], ids["b"]], "remainder": 0}
    assert await links.linked() == {"a": "entry", "b": "entry"}

  @pytest.mark.parametrize(
    ("code", "row"),
    [("ALREADY_BOOKED", {"linked_to": "other"}), ("ROW_IGNORED", {"is_ignored": True}), ("INVALID_CANDIDATE", {"status": "upcoming"})],
  )
  async def test_refuses_a_group_with_a_row_that_is_not_open(self, links: Links, code: str, row: dict[str, Any]) -> None:
    await links.entry(debit(10000), credit(10000, "1930"))
    await links.entry(*PAID_IN, name="other")
    await links.row("a", 5000)
    await links.row("b", 5000, **row)
    assert (await refusal(links.link("a", "b"))).code == code
    assert "a" not in await links.linked()

  async def test_refuses_a_sum_that_does_not_settle_the_verifikat(self, links: Links) -> None:
    await links.rows(a=3000, b=2000)
    await links.entry(debit(4999), credit(4999, "1930"))
    assert (await refusal(links.link("a", "b"))).code == "INVALID_CANDIDATE"

  async def test_refuses_a_net_zero_pair_without_a_line_each(self, links: Links) -> None:
    """The -3 000 row has no credit on 1630 to sit on: the direction, not the sum, is what is wrong."""
    await links.rows(a=3000, b=-3000)
    await links.entry(debit(3000), credit(3000, "1930"))
    assert (await refusal(links.link("a", "b"))).code == "WRONG_DIRECTION"

  async def test_links_a_net_zero_pair_with_a_line_each(self, links: Links) -> None:
    """crm#104"""
    await links.rows(a=10000, b=-10000)
    await links.entry(*PAID_AND_DRAWN)
    assert (await links.link("a", "b"))["via"] == "lines"

  async def test_links_a_combined_agi_line(self, links: Links) -> None:
    """crm#128"""
    await links.rows(a=-4521, b=-7704)
    await links.entry(*AGI)
    result = await links.link("a", "b")
    assert (result["via"], result["remainder"]) == ("line", 0)
    assert await links.linked() == {"a": "entry", "b": "entry"}

  async def test_joins_rows_already_on_the_verifikat_when_together_they_settle_it(self, links: Links) -> None:
    await links.entry(*AGI)
    await links.row("held", -4521, linked_to="entry")
    await links.row("a", -7704)
    assert (await links.link("a"))["via"] == "line"

  async def test_refuses_a_verifikat_linked_to_a_row_outside_the_group(self, links: Links) -> None:
    await links.entry(*PAID_IN)
    await links.row("elsewhere", 5000, linked_to="entry")
    await links.rows(a=3000, b=2000)
    assert (await refusal(links.link("a", "b"))).code == "ENTRY_ALREADY_LINKED"

  async def test_takes_a_partial_hit_back_and_reports_the_race(self, links: Links, monkeypatch: pytest.MonkeyPatch) -> None:
    await links.rows(a=3000, b=2000)
    await links.entry(*PAID_IN)
    await links.entry(*PAID_IN, name="other")
    links.meanwhile(monkeypatch, "read_linked_amounts", BOOKED_BY_ANOTHER, "b")
    assert (await refusal(links.link("a", "b"))).code == "LINK_RACE"
    assert await links.linked() == {"b": "other"}

  async def test_refuses_a_missing_row_and_an_empty_selection(self, links: Links) -> None:
    await links.row("a", 5000)
    await links.entry(*PAID_IN)
    assert (await refusal(links.link("a", "missing"))).code == "TRANSACTION_NOT_FOUND"
    assert (await refusal(links.link())).code == "INVALID_CANDIDATE"


class TestEvaluateWithARemainder:
  """crm#1043"""

  def test_the_net_on_the_account_and_whether_the_entry_moves_it(self) -> None:
    def net(*lines: LedgerLine) -> dict[str, Any]:
      return skattekonto_entry_net(as_lines(lines), "1630")

    assert net(*SUMMARISED) == {"net": Decimal("37499.25"), "has_line": True}
    assert net(debit(5000, "1930"), credit(5000, "2510")) == {"net": 0, "has_line": False}
    assert net(debit(100), credit(100)) == {"net": 0, "has_line": True}
    assert skattekonto_entry_net(None, "1630") == {"net": 0, "has_line": False}

  def test_an_exact_group_has_remainder_0_whatever_allow_remainder_says(self) -> None:
    for allow_remainder in (False, True):
      assert judge(AGI, [], [-4521, -7704], allow_remainder) == accepted("line", 0)
    assert judge(AGI, [-4521], [-7704]) == accepted("line", 0)

  def test_rows_that_do_not_settle_it_are_partial_only_on_allow_remainder(self) -> None:
    rows: list[Amount] = [100000, "-60000.5", -20000]
    assert judge(SUMMARISED, [], rows) == refused("not_settled", "17499.75")
    assert judge(SUMMARISED, [], rows, True) == accepted("partial", "17499.75")

  def test_the_remainder_is_the_net_minus_every_linked_row(self) -> None:
    # Net +1 000, rows +5 000: the unfetched part was -4 000.
    assert judge([debit(1000)], [], [3000, 2000], True) == accepted("partial", -4000)
    # Net -2 000 over both sides, rows +3 000: larger than the net.
    assert judge([debit(1000), credit(3000)], [], [3000], True) == accepted("partial", -5000)
    assert judge(SUMMARISED, [100000], ["-60000.5"], True)["remainder"] == Decimal("-2500.25")

  @pytest.mark.parametrize("allow_remainder", [False, True])
  def test_a_row_with_nothing_booked_on_its_side_is_the_wrong_direction(self, allow_remainder: bool) -> None:
    """crm#1846: linking -N to a verifikat that only debits N "left" 2N on it, more than it holds."""
    debit_only = [debit(10000), credit(10000, "1930")]
    assert judge(debit_only, [], [-10000], allow_remainder) == refused("wrong_direction", 20000, missing_side="credit")
    assert judge(debit_only, [], [-10000, -10000], allow_remainder)["reason"] == "wrong_direction"
    assert judge([credit(2000)], [], [3000], allow_remainder) == refused("wrong_direction", -5000, missing_side="debit")
    # One wrong-way row refuses the group: the link is all or nothing.
    assert judge([credit(2000)], [], [-500, 300], allow_remainder) == refused("wrong_direction", -1800, missing_side="debit")

  def test_the_right_way_round_still_links(self) -> None:
    debit_only = [debit(10000), credit(10000, "1930")]
    assert judge(debit_only, [], [10000]) == accepted("line", 0)
    assert judge(debit_only, [], [4000], True) == accepted("partial", 6000)
    # A verifikat with lines on both sides takes rows of both signs.
    assert judge(SUMMARISED, [], [-20000, 5000], True)["via"] == "partial"

  def test_one_matched_line_among_more_links_without_the_flag_and_reports_the_rest(self) -> None:
    assert judge(SUMMARISED, [], [300000]) == accepted("line", "-262500.75")

  def test_never_without_a_line_on_the_account_a_row_or_a_readable_amount(self) -> None:
    assert judge([debit(5000, "1930"), credit(5000, "2510")], [], [5000], True)["reason"] == "no_account_line"
    for linked, new in (([], []), ([], [NAN]), ([NAN], [5000])):
      evaluation = judge(SUMMARISED, linked, new, True)
      assert (evaluation["ok"], evaluation["reason"]) == (False, "not_settled")


@pytest.mark.asyncio
class TestLinkingWithARemainder:
  async def summarised(self, links: Links) -> None:
    await links.rows(a=100000, b="-60000.5", c=-20000)
    await links.entry(*SUMMARISED)

  @pytest.mark.parametrize("allow_remainder", [False, True])
  async def test_the_wrong_direction_refusal_offers_no_remainder(self, links: Links, allow_remainder: bool) -> None:
    await links.row("row", -10000)
    await links.entry(debit(10000), credit(10000, "1930"))
    error = await refusal(links.link_one(allow_remainder=allow_remainder))
    assert error.code == "WRONG_DIRECTION"
    for said in ("Riktningen stämmer inte", "verifikatet bokför bara debet på 1630", "allow_remainder ändrar inte det"):
      assert said in error.message
    for unsaid in ("står då kvar", "saknar en matchande rad"):
      assert unsaid not in error.message
    assert await links.linked() == {}

  async def test_a_fully_explained_verifikat_names_its_rows_and_offers_no_remainder(self, links: Links) -> None:
    await links.entry(*AGI)
    held = [await links.row("held-1", -4521, linked_to="entry"), await links.row("held-2", -7704, linked_to="entry")]
    await links.rows(a=-4521, b=-7704)
    error = await refusal(links.link("a", "b"))
    assert (error.code, error.linked_row_ids) == ("ENTRY_ALREADY_LINKED", held)
    for said in (", ".join(held), "2 händelser är kopplade", "Inget står kvar på verifikatet", "reconcile_unmatch"):
      assert said in error.message
    assert "allow_remainder" not in error.message

  async def test_a_partly_explained_verifikat_offers_the_remainder_link(self, links: Links) -> None:
    await links.entry(*SUMMARISED)
    await links.row("held", 100000, linked_to="entry")
    await links.row("c", -20000)
    error = await refusal(links.link("c"))
    assert error.code == "ENTRY_ALREADY_LINKED"
    assert "1 händelse är kopplad" in error.message
    assert "allow_remainder" in error.message

  async def test_refuses_the_group_without_the_flag_and_names_the_way_to_link_anyway(self, links: Links) -> None:
    await self.summarised(links)
    error = await refusal(links.link("a", "b", "c"))
    assert error.code == "INVALID_CANDIDATE"
    for said in ("motsvarar inte summan av de valda händelserna", "allow_remainder", "I bokföringen, saknas hos Skatteverket"):
      assert said in error.message
    assert await links.linked() == {}

  async def test_links_the_group_on_the_flag_and_leaves_the_verifikat_alone(self, links: Links) -> None:
    await self.summarised(links)
    ids = links.matching.ids
    before = await links.matching.books.entry(ids["entry"])
    result = await links.link("a", "b", "c", allow_remainder=True)
    assert result == {
      "journal_entry_id": ids["entry"],
      "via": "partial",
      "skattekonto_transaction_ids": [ids["a"], ids["b"], ids["c"]],
      "remainder": Decimal("17499.75"),
    }
    assert await links.linked() == {"a": "entry", "b": "entry", "c": "entry"}
    assert await links.matching.books.entry(ids["entry"]) == before

  async def test_more_rows_may_join_and_the_remainder_counts_those_before_them(self, links: Links) -> None:
    await links.entry(*SUMMARISED)
    await links.row("a", 100000, linked_to="entry")
    await links.row("b", "-60000.5", linked_to="entry")
    await links.row("c", -20000)
    result = await links.link("c", allow_remainder=True)
    assert (result["via"], result["remainder"]) == ("partial", Decimal("17499.75"))

  async def test_the_guard_rails_hold_with_the_flag(self, links: Links) -> None:
    await links.rows(a=100000, b="-60000.5", c=-20000)
    ids = links.matching.ids
    await links.entry(debit(5000, "1930"), credit(5000, "2510"), name="off 1630")
    await links.matching.draft_entry("draft", *SUMMARISED, on=DAY)
    await links.reversed("reversed", *SUMMARISED)
    for name, message in (("off 1630", "ingen rad på 1630"), ("draft", "bokfört verifikat"), ("reversed", "makulerat")):
      rows = [ids["a"], ids["b"], ids["c"]]
      error = await refusal(link_skattekonto_rows(links.session, links.company_id, rows, ids[name], allow_remainder=True))
      assert error.code == "INVALID_CANDIDATE"
      assert message in error.message
    assert await links.linked() == {}

  async def test_one_row_refused_without_the_flag_and_partial_with_it(self, links: Links) -> None:
    await links.row("row", -20000)
    await links.entry(*SUMMARISED)
    error = await refusal(links.link_one())
    assert error.code == "INVALID_CANDIDATE"
    assert "allow_remainder" in error.message
    result = await links.link_one(allow_remainder=True)
    assert (result["via"], result["remainder"]) == ("partial", Decimal("57499.25"))

  async def test_one_exact_row_reports_remainder_0_with_the_flag(self, links: Links) -> None:
    await links.row("row", 5000)
    await links.entry(*PAID_IN)
    result = await links.link_one(allow_remainder=True)
    assert (result["via"], result["remainder"]) == ("line", 0)

  async def test_unlinking_a_remainder_link_is_the_same_pointer_clear(self, links: Links) -> None:
    await links.row("row", -20000)
    await links.entry(*SUMMARISED)
    await links.link_one(allow_remainder=True)
    ids = links.matching.ids
    result = await unlink_skattekonto_row(links.session, links.company_id, ids["row"])
    assert result == {"skattekonto_transaction_id": ids["row"], "previous_journal_entry_id": ids["entry"]}
    assert await links.linked() == {}


class TestOn2012:
  """An enskild firma that runs the skattekonto on 2012 (PH 175)."""

  def test_settles_on_the_companys_account_only(self) -> None:
    paid_2012, paid_1630 = (debit(3000, "2012"), credit(3000, "1930")), (debit(3000), credit(3000, "1930"))
    assert one(3000, *paid_2012, account="2012") == Settles("line")
    assert one(3000, *paid_1630, account="2012") == NO
    assert one(3000, *paid_2012) == NO
    drawn = as_lines([debit(2500, "2013"), credit(2500, "2012")])
    assert skattekonto_entry_net(drawn, "2012") == {"net": -2500, "has_line": True}
    assert group([-4521, -7704], credit(4521, "2012"), credit(7704, "2012"), account="2012") == Settles("entry_total")

  @pytest.mark.asyncio
  async def test_names_the_account_in_the_refusal_and_links_on_it(self, links: Links) -> None:
    await links.matching.books.become("enskild_firma")
    await links.matching.books.settings(skattekonto_account="2012")
    await links.row("row", -2500)
    await links.entry(credit(2500), debit(2500, "2013"), name="on 1630")
    await links.entry(credit(2500, "2012"), debit(2500, "2013"))
    error = await refusal(links.link_one(entry="on 1630"))
    assert error.code == "INVALID_CANDIDATE"
    assert "ingen rad på 2012" in error.message
    result = await links.link_one()
    assert (result["via"], result["remainder"]) == ("line", 0)
