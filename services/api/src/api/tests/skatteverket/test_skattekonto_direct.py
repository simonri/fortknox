"""Port of src/extensions/general/skatteverket/__tests__/skattekonto-direct.test.ts (PH 171). The TS stubbed the line reads; here the
search runs over real verifikat."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from api.skatteverket import skattekonto_direct
from api.skatteverket.skattekonto_direct import (
  CounterLine,
  DirectProbe,
  find_direct_ledger_holders,
  find_direct_ledger_holders_for_ids,
  select_direct_holders,
)
from api.tests.banking.ingest_world import failing_statement
from api.tests.skatteverket.matching import Matching

type Line = tuple[str, str | int, str | int]
type Found = Mapping[str, Sequence[Mapping[str, Any]]]


def debit(account: str, amount: str | int) -> Line:
  return account, amount, 0


def credit(account: str, amount: str | int) -> Line:
  return account, 0, amount


def entry(id_: str, day: str, *lines: Line, **extra: Any) -> dict[str, Any]:
  return {
    "id": id_,
    "entry_date": day,
    "status": "posted",
    "voucher_series": "A",
    "voucher_number": int(id_[1:]),
    "description": f"Verifikat {id_}",
    "reverses_id": None,
    "reversed_by_id": None,
    "source_type": "import",
    "lines": [{"account_number": account, "debit_amount": Decimal(debit), "credit_amount": Decimal(credit)} for account, debit, credit in lines],
  } | extra


def probe(id_: str, day: str, account: str, net: int) -> DirectProbe:
  return DirectProbe(id_, day, CounterLine(account, Decimal(net)))


FEBRUARY_LINES = (credit("1930", 60400), debit("2510", 1779), debit("2650", 17637), debit("2710", 20430), debit("2731", 20563), credit("8314", 9))
FEBRUARY = entry("a14", "2026-02-28", *FEBRUARY_LINES)
"""A previous system's month verifikat: the bank pays the month's tax straight to the tax accounts, no 1630 line."""

FEBRUARY_ROWS = [
  probe("moms", "2026-02-12", "2650", 17637),
  probe("personalskatt", "2026-02-12", "2710", 20430),
  probe("avgifter", "2026-02-12", "2731", 20563),
  probe("fskatt", "2026-02-12", "2510", 1779),
  probe("inbetalning", "2026-02-13", "1930", -60400),
  probe("ranta", "2026-02-01", "8314", -9),
]
"""Each row of February as its booking's counter line in ledger sign: charges debit the tax account, the payment credits the bank."""


def held(found: Found) -> dict[str, list[str]]:
  return {id_: [holder["journal_entry_id"] for holder in holders] for id_, holders in found.items()}


def select(probes: DirectProbe | Sequence[DirectProbe], *entries: dict[str, Any], linked: Sequence[str] = (), account: str = "1630") -> dict[str, list[str]]:
  return held(select_direct_holders([probes] if isinstance(probes, DirectProbe) else probes, entries, set(linked), account))


class TestSelectDirectHolders:
  def test_finds_every_row_of_a_month_paid_straight_from_the_bank_without_1630(self) -> None:
    assert select(FEBRUARY_ROWS, FEBRUARY) == {row.id: ["a14"] for row in FEBRUARY_ROWS}
    [holder] = select_direct_holders(FEBRUARY_ROWS, [FEBRUARY], set(), "1630")["moms"]
    assert (holder["voucher_series"], holder["voucher_number"], holder["entry_date"], holder["status"]) == ("A", 14, "2026-02-28", "posted")

  def test_finds_a_bank_line_booked_straight_to_2510_for_the_payment_and_the_charge(self) -> None:
    bank = entry("b172", "2026-09-02", credit("1930", 618), debit("2510", 618), source_type="bank_transaction")
    assert select([probe("in", "2026-09-03", "1930", -618), probe("charge", "2026-09-14", "2510", 618)], bank) == {"in": ["b172"], "charge": ["b172"]}

  def test_finds_a_bank_line_booked_to_2510_for_a_row_the_rule_now_books_to_2518(self) -> None:
    """Migration 20261120150000 moved debiterad preliminärskatt from 2510 to 2518."""
    bank = entry("b180", "2026-11-03", credit("1930", 1779), debit("2510", 1779), source_type="bank_transaction")
    assert select([probe("charge", "2026-11-12", "2518", 1779), probe("moms", "2026-11-12", "2650", 1779)], bank) == {"charge": ["b180"], "moms": []}

  def test_never_reaches_the_neighbouring_month(self) -> None:
    """March's arbetsgivaravgifter equal February's to the krona."""
    assert select(probe("mars", "2026-03-12", "2731", 20563), FEBRUARY) == {"mars": []}

  def test_leaves_a_verifikat_with_a_line_on_the_skattekonto_to_the_other_guards(self) -> None:
    lines = (debit("1630", 100), credit("1930", 69354), debit("2650", 26482), debit("2510", 1779), debit("2710", 20430), debit("2731", 20563))
    assert select(probe("moms", "2026-05-12", "2650", 26482), entry("a33", "2026-05-31", *lines)) == {"moms": []}

  def test_reads_the_company_account(self) -> None:
    on_equity, payment = entry("v132", "2025-07-25", credit("1930", 5000), debit("2012", 5000)), probe("in", "2025-07-26", "1930", -5000)
    assert select(payment, on_equity, account="1630") == {"in": ["v132"]}
    assert select(payment, on_equity, account="2012") == {"in": []}

  def test_needs_a_payment_an_accrual_or_a_transfer_between_bank_accounts_never_holds_a_row(self) -> None:
    entries = [
      entry("l1", "2026-02-28", debit("7510", 20563), credit("2731", 20563)),
      entry("l2", "2026-02-28", credit("7510", 20563), debit("2731", 20563)),
      entry("t1", "2026-02-12", credit("1930", 60400), debit("1940", 60400)),
    ]
    rows = [probe("avgifter", "2026-02-12", "2731", 20563), probe("in", "2026-02-13", "1930", -60400)]
    assert select(rows, *entries) == {"avgifter": [], "in": []}

  def test_needs_the_same_side(self) -> None:
    """The salary credits 2710, the charge debits it."""
    salary = entry("s1", "2026-02-25", debit("7010", 60000), credit("2710", 20430), credit("1930", 39570))
    assert select(probe("personalskatt", "2026-02-12", "2710", 20430), salary) == {"personalskatt": []}

  def test_compares_the_net_on_the_account_lines_that_cancel_out_hold_nothing(self) -> None:
    cancelling = entry("a1", "2025-10-25", debit("1930", 15569), credit("1930", 15569))
    assert select(probe("in", "2025-10-25", "1930", -15569), cancelling) == {"in": []}

  def test_skips_cancelled_reversed_storno_opening_balance_and_linked_verifikat(self) -> None:
    lines, mirror = (credit("1930", 4288), debit("2650", 4288)), (debit("1930", 4288), credit("2650", 4288))
    moms = probe("moms", "2025-10-30", "2650", 4288)
    annulled = [entry("v10", "2025-10-30", *lines), entry("v11", "2025-10-30", *mirror, description="Annullering av A10")]
    assert select(moms, *annulled) == {"moms": []}
    for skipped in (
      entry("v12", "2025-10-29", *lines, status="reversed", reversed_by_id="v13"),
      entry("v13", "2025-10-29", *lines, reverses_id="v12"),
      entry("v14", "2025-10-01", *lines, source_type="opening_balance"),
    ):
      assert select(moms, skipped) == {"moms": []}
    linked = entry("v15", "2025-10-30", *lines)
    assert select(moms, linked) == {"moms": ["v15"]}
    assert select(moms, linked, linked=["v15"]) == {"moms": []}

  def test_counts_a_draft_bank_verifikat(self) -> None:
    """Committing it later would double the event too."""
    draft = entry("d1", "2026-02-10", credit("1930", 17637), debit("2650", 17637), status="draft", voucher_number=0)
    assert select(probe("moms", "2026-02-12", "2650", 17637), draft) == {"moms": ["d1"]}

  def test_lists_the_nearest_verifikat_first(self) -> None:
    lines = (credit("1930", 1779), debit("2510", 1779))
    early, near = entry("e1", "2026-02-02", *lines), entry("e2", "2026-02-11", *lines)
    assert select(probe("fskatt", "2026-02-12", "2510", 1779), early, near) == {"fskatt": ["e2", "e1"]}

  def test_answers_every_probe_empty_for_a_zero_line_or_a_line_on_the_skattekonto(self) -> None:
    assert select([probe("zero", "2026-02-12", "2650", 0), probe("self", "2026-02-12", "1630", 100)], FEBRUARY) == {"zero": [], "self": []}


def test_the_same_counter_line_is_the_account_and_the_amount_to_the_ore() -> None:
  assert CounterLine("1650", Decimal("-100.1")).same_as(CounterLine("1650", Decimal("-100.10")))
  assert not CounterLine("1650", Decimal("-100.1")).same_as(CounterLine("1650", Decimal("-100.11")))
  assert not CounterLine("1650", Decimal(-100)).same_as(CounterLine("2650", Decimal(-100)))
  assert not CounterLine("2650", Decimal(-100)).same_as(CounterLine("2650", Decimal(100)))


class Search:
  """The search over a company's verifikat, and the windows it read."""

  def __init__(self, matching: Matching, monkeypatch: pytest.MonkeyPatch) -> None:
    self.matching = matching
    self.windows: list[tuple[str, str]] = []
    fetch = skattekonto_direct.fetch_entry_lines
    window = skattekonto_direct._read_window

    async def fetching(session: Any, **kwargs: Any) -> Any:
      self.windows.append(self._last)
      return await fetch(session, **kwargs)

    def windowed(first: str, last: str) -> tuple[str, str]:
      self._last = window(first, last)
      return self._last

    monkeypatch.setattr(skattekonto_direct, "fetch_entry_lines", fetching)
    monkeypatch.setattr(skattekonto_direct, "_read_window", windowed)

  async def __call__(self, *probes: DirectProbe) -> dict[str, list[str]]:
    found = held(await find_direct_ledger_holders(self.matching.session, self.matching.company_id, probes, "1630"))
    return {id_: [self.matching.names[holder] for holder in holders] for id_, holders in found.items()}


@pytest.fixture
def search(matching: Matching, monkeypatch: pytest.MonkeyPatch) -> Search:
  return Search(matching, monkeypatch)


@pytest.mark.asyncio
class TestFindDirectLedgerHolders:
  async def test_reads_the_months_of_the_probes_with_the_annulment_lookaround_once(self, search: Search) -> None:
    await search.matching.entry("other", credit("1930", 999), debit("6110", 999), on="2026-02-20")
    await search.matching.entry("a14", *FEBRUARY_LINES, on="2026-02-28")
    assert await search(*FEBRUARY_ROWS) == {row.id: ["a14"] for row in FEBRUARY_ROWS}
    assert search.windows == [("2026-01-01", "2026-03-31")]

  async def test_a_verifikat_a_skatteverket_row_is_linked_to_holds_nothing(self, search: Search) -> None:
    await search.matching.entry("a14", *FEBRUARY_LINES, on="2026-02-28")
    await search.matching.row("booked", -17637, on="2026-02-12", linked_to="a14")
    assert await search(FEBRUARY_ROWS[0]) == {"moms": []}

  async def test_reads_months_far_apart_separately(self, search: Search) -> None:
    assert await search(probe("jan", "2025-01-12", "2650", 100), probe("dec", "2025-12-12", "2650", 100)) == {"jan": [], "dec": []}
    assert search.windows == [("2024-12-01", "2025-03-03"), ("2025-10-31", "2026-01-31")]

  async def test_reads_nothing_without_a_usable_probe(self, search: Search) -> None:
    assert await search(probe("zero", "2026-02-12", "2650", 0)) == {"zero": []}
    assert search.windows == []

  @pytest.mark.parametrize("statement", ["FROM journal_entries", "SELECT DISTINCT journal_entry_id FROM skattekonto_transactions"])
  async def test_fails_closed_with_a_swedish_message_when_a_read_fails(self, search: Search, statement: str) -> None:
    await search.matching.entry("a14", *FEBRUARY_LINES, on="2026-02-28")
    async with failing_statement(search.matching.session, statement, "read failed"):
      with pytest.raises(RuntimeError, match=r"^Kunde inte kontrollera om händelsen redan finns i bokföringen: .*read failed.* Försök igen\.$"):
        await search(FEBRUARY_ROWS[0])


@pytest.mark.asyncio
class TestFindDirectLedgerHoldersForIds:
  async def test_reads_the_open_rows_and_keeps_each_counter_line_beside_its_holders(self, matching: Matching) -> None:
    await matching.entry("a14", *FEBRUARY_LINES, on="2026-02-28")
    await matching.entry("own", debit("2650", 5), credit("1630", 5), on="2026-02-12")
    await matching.row("moms", -17637, "Moms dec 2025", on="2026-02-12")
    await matching.row("norule", -5, "Okänd händelse", on="2026-02-12")
    await matching.row("ignored", -17637, "Moms dec 2025", on="2026-02-12", is_ignored=True)
    await matching.row("linked", -5, "Moms dec 2025", on="2026-02-12", linked_to="own")
    counter = CounterLine("2650", Decimal(17637))
    asked: list[str] = []

    async def counter_of(row: dict[str, Any]) -> CounterLine | None:
      asked.append(matching.names[row["id"]])
      return counter if row["transaktionstext"].startswith("Moms") else None

    ids = [matching.ids[name] for name in ("moms", "norule", "ignored", "linked")]
    found = await find_direct_ledger_holders_for_ids(matching.session, matching.company_id, ids, "1630", counter_of)
    assert sorted(asked) == ["moms", "norule"]
    assert list(found) == [matching.ids["moms"]]
    [direct] = found.values()
    assert (direct.counter, [holder["journal_entry_id"] for holder in direct.holders]) == (counter, [matching.ids["a14"]])

  async def test_reads_nothing_for_no_ids(self) -> None:
    async def counter_of(_row: dict[str, Any]) -> CounterLine | None:
      raise AssertionError("asked for a counter line")

    session: Any = None
    assert await find_direct_ledger_holders_for_ids(session, uuid4(), [], "1630", counter_of) == {}
