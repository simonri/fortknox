"""Port of src/lib/reconciliation/__tests__/ledger-settlement.test.ts (crm#1074): verifikat settled against each other on
a bank account. Here: the policy (settle_ledger_entries, undo_ledger_settlement) and the rule that says when a settlement
holds (resolve_ledger_settlements), on real rows where the TS ran over an in-memory database.

The bank bridge, the matcher and the item listing honour a settlement here too.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.zod import safe_parse
from api.reconciliation import bank_reconciliation as bank
from api.reconciliation import ledger_settlement_store as store
from api.reconciliation.items import list_account_items
from api.reconciliation.ledger_settlement import settle_ledger_entries, undo_ledger_settlement
from api.reconciliation.schemas import ReconciliationPairSchema
from api.tests.fixtures.pg import Seeded, scalar, seed_company
from api.tests.reconciliation.conftest import Recorder
from api.tests.reconciliation.rows import bank_lines, cash_account, entry, failing_statements, junction, reverse, transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

MARCH_18, APRIL_21 = date(2026, 3, 18), date(2026, 4, 21)


class Ticket:
  """The ticket: a verifikat that wrongly credits the bank account and a rättelse booked by hand the month after, with no
  bank row for either; an unrelated verifikat without a bank row; and a linked bank row."""

  def __init__(self, session: AsyncSession, s: Seeded) -> None:
    self.session, self.s = session, s

  async def seed(self, correction: int | str = 1250, **extra: Any) -> "Ticket":
    self.cash = await cash_account(self.session, self.s.company_id, "1930", is_primary=True)
    self.key = f"bank:{self.cash}"
    self.wrong = str(await entry(self.session, self.s, 1, bank_lines(-1250), on=MARCH_18))
    self.correction = str(await entry(self.session, self.s, 2, bank_lines(correction), on=APRIL_21, **extra))
    self.open_item = str(await entry(self.session, self.s, 3, bank_lines(300), on=date(2026, 3, 5)))
    booked = await entry(self.session, self.s, 4, bank_lines(990), on=date(2026, 3, 10))
    self.booked = str(booked)
    await transaction(self.session, self.s, 1000, date(2026, 3, 10), journal_entry_id=booked, cash_account_id=self.cash)
    # The bank's history starts before every window here (crm#1221), so every figure is the settlement's alone.
    await transaction(self.session, self.s, 1, date(2025, 12, 31), is_ignored=True, cash_account_id=self.cash)
    return self

  async def settle(self, *ids: str, dry_run: bool = False, key: str | None = None) -> dict[str, Any]:
    return await settle_ledger_entries(
      self.session, self.s.company_id, self.s.user_id, key or self.key, list(ids) or [self.wrong, self.correction], dry_run=dry_run
    )

  async def rows(self) -> list[Any]:
    found = await self.session.execute(text("SELECT * FROM account_reconciliation_settlements WHERE company_id = :c ORDER BY amount"), {"c": self.s.company_id})
    return list(found.mappings())


@pytest.fixture
def ticket(session: AsyncSession, tenant: Seeded) -> Ticket:
  return Ticket(session, tenant)


class TestReconciliationPairSchema:
  async def test_accepts_verifikat_with_no_outside_row_only_when_there_are_at_least_two_of_them(self) -> None:
    row, wrong, correction = (str(uuid4()) for _ in range(3))
    alone = safe_parse(ReconciliationPairSchema, {"journal_entry_ids": [wrong, correction]})
    assert alone.success and alone.data is not None
    assert alone.data.external_ids == []
    assert safe_parse(ReconciliationPairSchema, {"external_ids": [], "journal_entry_ids": [wrong, correction]}).success

    single = safe_parse(ReconciliationPairSchema, {"journal_entry_ids": [wrong]})
    assert single.error is not None
    assert list(single.error.issues[0].path) == ["external_ids"]
    assert not safe_parse(ReconciliationPairSchema, {"external_ids": [], "journal_entry_ids": [wrong]}).success
    # The shapes that existed before are untouched.
    assert safe_parse(ReconciliationPairSchema, {"external_ids": [row], "journal_entry_ids": [wrong]}).success
    assert not safe_parse(ReconciliationPairSchema, {"external_ids": [row], "journal_entry_ids": []}).success


class TestSettleLedgerEntries:
  async def test_settles_the_wrong_verifikat_against_the_rattelse_booked_a_month_later_recording_who_and_the_amounts(self, ticket: Ticket) -> None:
    t = await ticket.seed()
    result = await t.settle()
    settlement = result["settlement"]
    assert (result["ok"], settlement["account_number"]) == (True, "1930")
    assert settlement["entries"] == [
      {"journal_entry_id": t.wrong, "voucher_series": "A", "voucher_number": 1, "entry_date": "2026-03-18", "amount": -1250},
      {"journal_entry_id": t.correction, "voucher_series": "A", "voucher_number": 2, "entry_date": "2026-04-21", "amount": 1250},
    ]
    rows = await t.rows()
    assert {str(r["settlement_id"]) for r in rows} == {settlement["settlement_id"]}
    assert [(str(r["journal_entry_id"]), r["amount"], r["settled_by"], r["account_number"], r["link_basis"]) for r in rows] == [
      (t.wrong, -1250, t.s.user_id, "1930", "user_confirmed"),
      (t.correction, 1250, t.s.user_id, "1930", "user_confirmed"),
    ]

  async def test_writes_nothing_to_the_verifikat_or_their_lines(self, ticket: Ticket) -> None:
    t = await ticket.seed()
    snapshot = """
      SELECT (SELECT json_agg(e ORDER BY id) FROM journal_entries e WHERE company_id = :c)::text
          || (SELECT json_agg(l ORDER BY id) FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id WHERE e.company_id = :c)::text
          || (SELECT json_agg(t ORDER BY id) FROM transactions t WHERE company_id = :c)::text
    """.replace("ORDER BY id) FROM journal_entry_lines", "ORDER BY l.id) FROM journal_entry_lines")
    before = await scalar(t.session, snapshot, c=t.s.company_id)
    assert (await t.settle())["ok"] is True
    assert await scalar(t.session, snapshot, c=t.s.company_id) == before

  async def test_previews_without_writing_on_a_dry_run(self, ticket: Ticket) -> None:
    t = await ticket.seed()
    result = await t.settle(dry_run=True)
    assert (result["ok"], result["settlement"]["settlement_id"], result["settlement"]["account_number"]) == (True, None, "1930")
    assert await t.rows() == []

  async def test_settles_three_verifikat_that_net_to_zero_together(self, ticket: Ticket) -> None:
    t = await ticket.seed()
    half = str(await entry(t.session, t.s, 10, bank_lines(1000), on=date(2026, 4, 2)))
    other_half = str(await entry(t.session, t.s, 11, bank_lines(250), on=date(2026, 5, 2)))
    assert (await t.settle(t.wrong, half, other_half))["ok"] is True
    assert len(await t.rows()) == 3

  async def test_takes_a_partly_allocated_verifikat_at_what_its_bank_slices_leave_open(self, ticket: Ticket) -> None:
    """A 1:N slice of another bank row already explains 250 of the 1250 the rättelse puts back: 1000 is what the list
    shows for it."""
    t = await ticket.seed()
    other_row = await transaction(t.session, t.s, 250, APRIL_21, cash_account_id=t.cash)
    await junction(t.session, t.s, other_row, UUID(t.correction), 250)
    assert (await t.settle())["code"] == "PAIR_NOT_CLOSED"
    rest = str(await entry(t.session, t.s, 12, bank_lines(250), on=date(2026, 4, 22)))
    result = await t.settle(t.wrong, t.correction, rest)
    assert result["ok"] is True
    assert [e["amount"] for e in result["settlement"]["entries"]] == [-1250, 1000, 250]


class TestRefuses:
  async def test_fewer_than_two_different_verifikat(self, ticket: Ticket) -> None:
    t = await ticket.seed()
    assert (await t.settle(t.wrong))["code"] == "UNSUPPORTED_PAIR_SHAPE"
    assert (await t.settle(t.wrong, t.wrong))["code"] == "UNSUPPORTED_PAIR_SHAPE"

  async def test_an_account_that_is_not_a_sek_bank_account_or_not_the_companys(self, ticket: Ticket) -> None:
    t = await ticket.seed()
    assert (await t.settle(key="skattekonto"))["code"] == "UNSUPPORTED_PAIR_SHAPE"
    assert (await t.settle(key="manual:1510"))["code"] == "UNSUPPORTED_PAIR_SHAPE"
    eur = await t.settle(key=f"bank:{await cash_account(t.session, t.s.company_id, '1932', currency='EUR')}")
    assert eur["code"] == "UNSUPPORTED_PAIR_SHAPE"
    assert "SEK" in eur["message"]
    theirs = await cash_account(t.session, (await seed_company(t.session)).company_id, "1930")
    assert (await t.settle(key=f"bank:{theirs}"))["code"] == "NOT_FOUND"
    assert (await t.settle(key=f"bank:{uuid4()}"))["code"] == "NOT_FOUND"
    assert await t.rows() == []

  async def test_a_verifikat_that_does_not_exist_or_belongs_to_another_company(self, ticket: Ticket) -> None:
    t = await ticket.seed()
    other = await seed_company(t.session)
    foreign = str(await entry(t.session, other, 1, bank_lines(1250), on=APRIL_21))
    assert (await t.settle(t.wrong, str(uuid4())))["code"] == "ENTRY_NOT_FOUND"
    assert (await t.settle(t.wrong, foreign))["code"] == "ENTRY_NOT_FOUND"
    assert await t.rows() == []

  async def test_a_makulerat_verifikat_and_a_draft(self, ticket: Ticket) -> None:
    t = await ticket.seed()
    await reverse(t.session, t.s, UUID(t.correction), 5, bank_lines(-1250), on=APRIL_21)
    assert (await t.settle())["code"] == "ENTRY_REVERSED"
    draft = str(await entry(t.session, t.s, 0, bank_lines(1250), on=APRIL_21, status="draft"))
    assert (await t.settle(t.wrong, draft))["code"] == "ENTRY_NOT_FOUND"

  async def test_a_verifikat_that_already_has_a_bank_row(self, ticket: Ticket) -> None:
    t = await ticket.seed()
    mirror = str(await entry(t.session, t.s, 20, bank_lines(-990), on=date(2026, 3, 11)))
    result = await t.settle(t.booked, mirror)
    assert result["code"] == "ENTRY_NOT_OPEN"
    assert "bankrad" in result["message"]

  async def test_a_verifikat_with_no_line_on_the_account_an_opening_balance_and_a_storno(self, ticket: Ticket) -> None:
    """An opening balance is one on the fiscal year's first day (account_ib_floor's rule at the pin)."""
    t = await ticket.seed()
    no_line = str(await entry(t.session, t.s, 6, bank_lines(1250, "1940"), on=APRIL_21))
    opening = str(await entry(t.session, t.s, 7, bank_lines(1250), on=date(2026, 1, 1), source_type="opening_balance"))
    original = await entry(t.session, t.s, 8, bank_lines(-1250), on=APRIL_21)
    storno = str(await reverse(t.session, t.s, original, 9, bank_lines(1250), on=APRIL_21))
    for other in (no_line, opening, storno):
      assert (await t.settle(t.wrong, other))["code"] == "ENTRY_NOT_OPEN"

  async def test_verifikat_that_do_not_net_to_exactly_zero_down_to_one_ore(self, ticket: Ticket) -> None:
    t = await ticket.seed("1249.99")
    result = await t.settle()
    assert result["code"] == "PAIR_NOT_CLOSED"
    assert "0,01" in result["message"]
    # Two unrelated verifikat of different amounts never pair.
    assert (await t.settle(t.wrong, t.open_item))["code"] == "PAIR_NOT_CLOSED"
    assert await t.rows() == []

  async def test_a_verifikat_that_is_already_settled_and_a_lost_race_on_the_write(self, ticket: Ticket, monkeypatch: pytest.MonkeyPatch) -> None:
    t = await ticket.seed()
    settled = await t.settle()
    again = await t.settle()
    assert again["code"] == "ALREADY_SETTLED"
    assert settled["settlement"]["settlement_id"] in again["message"]
    assert len(await t.rows()) == 2

    # Someone else's settlement lands between this caller's checks and its insert: the unique index answers, and nothing
    # is half-written.
    monkeypatch.setattr(store, "fetch_live_ledger_settlements", Recorder([]))
    assert (await t.settle())["code"] == "LINK_RACE"
    assert len(await t.rows()) == 2


class TestUndoLedgerSettlement:
  async def test_stamps_who_and_when_and_the_verifikat_are_free_to_be_settled_again(self, ticket: Ticket) -> None:
    """The listing half of the TS's case (they come back to the ledger-only list) goes with the readers."""
    t = await ticket.seed()
    settlement_id = (await t.settle())["settlement"]["settlement_id"]
    undone = await undo_ledger_settlement(t.session, t.s.company_id, t.s.user_id, t.key, settlement_id)
    assert undone is not None
    assert (undone["settlement_id"], sorted(undone["journal_entry_ids"])) == (settlement_id, sorted([t.wrong, t.correction]))
    assert all(r["undone_by"] == t.s.user_id and r["undone_at"] is not None for r in await t.rows())
    assert (await t.settle())["ok"] is True

  async def test_returns_none_for_an_id_that_is_no_live_settlement_on_the_account(self, ticket: Ticket) -> None:
    t = await ticket.seed()
    settlement_id = (await t.settle())["settlement"]["settlement_id"]
    other = await seed_company(t.session)

    async def undo(key: str, sid: str, company: UUID = t.s.company_id) -> dict[str, Any] | None:
      return await undo_ledger_settlement(t.session, company, t.s.user_id, key, sid)

    assert await undo(t.key, str(uuid4())) is None
    assert await undo("skattekonto", settlement_id) is None
    assert await undo(t.key, settlement_id, other.company_id) is None
    assert await undo(t.key, settlement_id) is not None
    # Already undone: nothing left to stamp.
    assert await undo(t.key, settlement_id) is None


MARCH, APRIL, BOTH = ("2026-03-01", "2026-03-31"), ("2026-04-01", "2026-04-30"), ("2026-03-01", "2026-04-30")


class TestTheBankBridgeDoesNotMoveWhenVerifikatAreSettled:
  KEPT = (
    "bank_transaction_total",
    "gl_1930_balance",
    "gl_1930_period_movement",
    "difference",
    "unexplained_difference",
    "is_reconciled",
    "matched_count",
    "unmatched_transaction_count",
    "unmatched_transaction_total",
  )

  async def status(self, t: Ticket, window: tuple[str, str]) -> dict[str, Any]:
    return await bank.get_reconciliation_status(t.session, t.s.company_id, *window, "1930", "SEK", str(t.cash), True)

  def kept(self, status: dict[str, Any]) -> dict[str, Any]:
    return {key: status[key] for key in self.KEPT}

  def ledger_side(self, status: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(status[key] for key in ("unmatched_gl_line_count", "unmatched_gl_line_total", "settled_gl_entry_count", "settled_gl_line_total"))

  async def test_both_verifikat_in_the_window_they_leave_the_list_together_and_every_figure_stays(self, ticket: Ticket) -> None:
    t = await ticket.seed()
    before = await self.status(t, BOTH)
    assert (self.ledger_side(before), before["unexplained_difference"]) == ((3, 300, 0, 0), 10)
    await t.settle()
    after = await self.status(t, BOTH)
    assert self.kept(after) == self.kept(before)
    # They net to zero inside the window, so nothing needs carrying.
    assert self.ledger_side(after) == (1, 300, 0, 0)

  async def test_only_the_wrong_verifikat_in_the_window_its_amount_moves_to_its_own_line(self, ticket: Ticket) -> None:
    t = await ticket.seed()
    before = await self.status(t, MARCH)
    assert (self.ledger_side(before), before["difference"], before["unexplained_difference"]) == ((2, -950, 0, 0), 960, 10)
    await t.settle()
    after = await self.status(t, MARCH)
    assert self.kept(after) == self.kept(before)
    assert self.ledger_side(after) == (1, 300, 1, -1250)
    # The identity the bridge is built on, with the new term.
    explained = after["difference"] - after["unmatched_transaction_total"] + after["unmatched_gl_line_total"] + after["settled_gl_line_total"]
    assert explained == after["unexplained_difference"]

  async def test_only_the_rattelse_in_the_window_the_same_mirrored(self, ticket: Ticket) -> None:
    t = await ticket.seed()
    before = await self.status(t, APRIL)
    assert (self.ledger_side(before), before["unexplained_difference"]) == ((1, 1250, 0, 0), 0)
    await t.settle()
    after = await self.status(t, APRIL)
    assert self.kept(after) == self.kept(before)
    assert self.ledger_side(after) == (0, 0, 1, 1250)

  async def test_a_settlement_that_no_longer_holds_hides_nothing_a_bank_row_turns_up_for_the_wrong_verifikat(self, ticket: Ticket) -> None:
    t = await ticket.seed()
    await t.settle()
    assert (await self.status(t, BOTH))["unmatched_gl_line_count"] == 1
    await transaction(t.session, t.s, -1250, MARCH_18, journal_entry_id=UUID(t.wrong), cash_account_id=t.cash)
    assert self.ledger_side(await self.status(t, BOTH)) == (2, 1550, 0, 0)
    assert self.ledger_side(await self.status(t, APRIL)) == (1, 1250, 0, 0)

  async def test_a_settlement_whose_amounts_no_longer_net_to_zero_hides_nothing_either(self, ticket: Ticket) -> None:
    """The TS changes the rättelse's bank line to 1200; here a split takes 50 of it, which leaves the same 1200 open."""
    t = await ticket.seed()
    await t.settle()
    part = await transaction(t.session, t.s, 50, APRIL_21, cash_account_id=t.cash)
    await junction(t.session, t.s, part, UUID(t.correction), 50)
    after = await self.status(t, BOTH)
    assert (after["unmatched_gl_line_count"], after["settled_gl_entry_count"]) == (3, 0)

  async def test_a_makulerat_verifikat_breaks_its_settlement_the_other_one_is_back_in_the_list(self, ticket: Ticket) -> None:
    t = await ticket.seed()
    await t.settle()
    await reverse(t.session, t.s, UUID(t.correction), 9, bank_lines(-1250), on=APRIL_21)
    march = await self.status(t, MARCH)
    assert (march["unmatched_gl_line_count"], march["settled_gl_entry_count"]) == (2, 0)


class TestTheBankMatcherLeavesSettledVerifikatAlone:
  async def test_proposes_the_wrong_verifikat_for_a_bank_row_of_the_same_amount_only_until_it_is_settled(self, ticket: Ticket) -> None:
    t = await ticket.seed()
    await transaction(t.session, t.s, -1250, MARCH_18, cash_account_id=t.cash)

    async def proposed() -> list[str]:
      result = await bank.run_reconciliation(
        t.session, t.s.company_id, t.s.user_id, date_from=MARCH[0], date_to=MARCH[1], dry_run=True, account_number="1930", cash_account_id=str(t.cash)
      )
      return [m.gl_line["journal_entry_id"] for m in result.matches]

    assert await proposed() == [t.wrong]
    await t.settle()
    assert await proposed() == []


class TestResolveLedgerSettlements:
  async def test_makes_no_read_for_an_empty_window(self, session: AsyncSession, tenant: Seeded) -> None:
    async with failing_statements(session, "account_reconciliation_settlements", "boom", "P0001"):
      resolved = await store.resolve_ledger_settlements(session, tenant.company_id, "1930", {}, Recorder({}))
    assert resolved.settled == {}

  async def test_reads_the_span_only_when_the_window_cuts_a_settlement(self, ticket: Ticket) -> None:
    t = await ticket.seed()
    await t.settle()
    window = {t.wrong: Decimal(-1250), t.correction: Decimal(1250)}
    span = Recorder({})
    both = await store.resolve_ledger_settlements(t.session, t.s.company_id, "1930", window, span)
    assert {i: e.outside_window for i, e in both.settled.items()} == {t.wrong: False, t.correction: False}
    assert span.calls == []

    span_cut = Recorder(window)
    one = await store.resolve_ledger_settlements(t.session, t.s.company_id, "1930", {t.wrong: Decimal(-1250)}, span_cut)
    assert span_cut.calls == [(("2026-03-18", "2026-04-21"), {})]
    assert (one.settled[t.wrong].amount, one.settled[t.wrong].outside_window) == (-1250, True)

  async def test_settles_nothing_when_the_read_fails(self, ticket: Ticket) -> None:
    """Every verifikat stays listed (the status half of the TS's case goes with the readers)."""
    t = await ticket.seed()
    await t.settle()
    window = {t.wrong: Decimal(-1250), t.correction: Decimal(1250)}
    async with failing_statements(t.session, "account_reconciliation_settlements", "boom", "P0001"):
      resolved = await store.resolve_ledger_settlements(t.session, t.s.company_id, "1930", window, Recorder(window))
    assert (resolved.settled, resolved.broken) == ({}, {})


BOTH, MARCH, APRIL = ("2026-03-01", "2026-04-30"), ("2026-03-01", "2026-03-31"), ("2026-04-01", "2026-04-30")


async def listed(t: Ticket, window: tuple[str, str], bucket: str | None = None) -> list[dict[str, Any]]:
  result = await list_account_items(t.session, t.s.company_id, t.key, bucket=bucket, window_from=window[0], window_to=window[1])
  assert result is not None
  return result["items"]


def ledger_ids(items: list[dict[str, Any]], bucket: str) -> list[str]:
  return [i["item_id"] for i in items if i["side"] == "ledger" and i["bucket"] == bucket]


class TestListAccountItemsWithSettledVerifikat:
  async def test_moves_them_from_unmatched_ledger_to_matched_each_naming_the_other(self, ticket: Ticket) -> None:
    t = await ticket.seed()
    settlement_id = (await t.settle())["settlement"]["settlement_id"]

    assert ledger_ids(await listed(t, BOTH, "unmatched_ledger"), "unmatched_ledger") == [t.open_item]

    matched = await listed(t, BOTH, "matched")
    # The settlement rows are read without an order, as in the TS.
    assert sorted(ledger_ids(matched, "matched")) == sorted([t.wrong, t.correction])
    wrong = next(i for i in matched if i["item_id"] == t.wrong)
    assert (wrong["item_type"], wrong["amount"], wrong["date"], wrong["actions"]) == ("journal_entry", -1250, "2026-03-18", ["unmatch"])
    settlement = wrong["settlement"]
    assert (settlement["settlement_id"], settlement["state"], settlement["settled_by"]) == (settlement_id, "settled", str(t.s.user_id))
    assert settlement["counterparts"] == [
      {"journal_entry_id": t.correction, "voucher_series": "A", "voucher_number": 2, "entry_date": "2026-04-21", "amount": 1250}
    ]
    assert "ib_eligible" not in wrong
    # The bank row that was matched all along is still there.
    assert [i["linked_journal_entry_id"] for i in matched if i["side"] == "external"] == [t.booked]

  async def test_shows_the_wrong_verifikat_as_matched_in_its_own_month_naming_the_rattelse_dated_outside_it(self, ticket: Ticket) -> None:
    t = await ticket.seed()
    await t.settle()
    assert ledger_ids(await listed(t, MARCH, "unmatched_ledger"), "unmatched_ledger") == [t.open_item]
    march = await listed(t, MARCH)
    assert ledger_ids(march, "matched") == [t.wrong]
    assert next(i for i in march if i["item_id"] == t.wrong)["settlement"]["counterparts"] == [
      {"journal_entry_id": t.correction, "voucher_series": "A", "voucher_number": 2, "entry_date": "2026-04-21", "amount": 1250}
    ]
    assert await listed(t, APRIL, "unmatched_ledger") == []

  async def test_keeps_a_verifikat_whose_settlement_broke_in_unmatched_ledger_flagged_with_the_undo_among_its_actions(self, ticket: Ticket) -> None:
    t = await ticket.seed()
    settlement_id = (await t.settle())["settlement"]["settlement_id"]
    await transaction(t.session, t.s, -1250, MARCH_18, journal_entry_id=UUID(t.wrong), cash_account_id=t.cash)

    ledger = {i["item_id"]: i for i in await listed(t, BOTH, "unmatched_ledger")}
    correction = ledger[t.correction]
    assert (correction["settlement"]["settlement_id"], correction["settlement"]["state"]) == (settlement_id, "broken")
    assert correction["actions"] == ["match", "review", "unmatch"]
    assert "settlement" not in ledger[t.open_item]
    assert ledger_ids(await listed(t, BOTH, "matched"), "matched") == []

  async def test_lists_nothing_extra_and_reads_no_candidate_list_for_an_account_without_settlements(
    self, ticket: Ticket, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    t = await ticket.seed()
    unlinked = Recorder([])
    monkeypatch.setattr(bank, "fetch_unlinked_gl_lines", unlinked)
    assert [i["linked_journal_entry_id"] for i in await listed(t, BOTH, "matched")] == [t.booked]
    assert unlinked.calls == []
