"""Port of src/lib/reconciliation/__tests__/skattekonto-split.test.ts (14 cases, crm#1183): one skattekonto event over
several open verifikat.

As in the TS, the engine's status and the two skattekonto link helpers are replaced; the row, the verifikat and the
settlements the TS queued on its Supabase double are real rows.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.reconciliation import ledger_settlement_store as store
from api.reconciliation import skattekonto_reconciliation as skattekonto
from api.reconciliation.skattekonto_reconciliation import SkattekontoReconciliationResult
from api.reconciliation.skattekonto_split import release_skattekonto_settlement_of, split_skattekonto_row, undo_skattekonto_settlement
from api.skatteverket import service as skatteverket
from api.tests.fixtures.pg import Seeded
from api.tests.reconciliation.conftest import Recorder
from api.tests.reconciliation.rows import bank_lines, entry, failing_statements, reverse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

APRIL_23 = date(2026, 4, 23)


class Facts:
  """The event (+29) and the two verifikat: a77 (+37 on 1630) and a76 (-8)."""

  def __init__(self, session: AsyncSession, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.s = session, s
    self.status, self.link, self.unlink = Recorder(), Recorder({"via": "partial", "remainder": 8}), Recorder({})
    monkeypatch.setattr(skattekonto, "get_skattekonto_reconciliation_status", self.status)
    monkeypatch.setattr(skatteverket, "link_skattekonto_row", self.link)
    monkeypatch.setattr(skatteverket, "unlink_skattekonto_row", self.unlink)

  async def seed(self) -> "Facts":
    self.a77 = str(await entry(self.session, self.s, 77, bank_lines(37, "1630"), on=APRIL_23))
    self.a76 = str(await entry(self.session, self.s, 76, bank_lines(-8, "1630"), on=APRIL_23))
    self.row = await self.skv_row()
    self.open_ledger({self.a77: 37, self.a76: -8})
    return self

  async def skv_row(self, **extra: Any) -> str:
    row_id = str(uuid4())
    values = {"je": None, "ign": False, "status": "booked", **extra}
    await self.session.execute(
      text("""
        INSERT INTO skattekonto_transactions
          (id, company_id, dedup_key, transaktionsdatum, transaktionstext, belopp_skatteverket, status, journal_entry_id, is_ignored)
        VALUES (:id, :c, :k, DATE '2026-04-23', 'Intäktsränta', 29, :status, :je, :ign)
      """),
      {"id": UUID(row_id), "c": self.s.company_id, "k": row_id, **values},
    )
    return row_id

  def open_ledger(self, amounts: dict[str, float | int]) -> None:
    self.status.result = SkattekontoReconciliationResult(
      status={},
      open_ledger={i: {"journal_entry_id": i, "amount": Decimal(str(a)), "status": "posted", "entry_date": "2026-04-23"} for i, a in amounts.items()},
    )

  async def split(self, *ids: str, row: str | None = None, **options: Any) -> dict[str, Any]:
    return await split_skattekonto_row(self.session, self.s.company_id, self.s.user_id, row or self.row, list(ids) or [self.a77, self.a76], **options)

  async def members(self) -> list[Any]:
    found = await self.session.execute(
      text("SELECT * FROM account_reconciliation_settlements WHERE company_id = :c ORDER BY amount DESC"), {"c": self.s.company_id}
    )
    return list(found.mappings())

  async def settle(self, *entries: tuple[str, int], account: str = "1630") -> str:
    settlement_id = str(uuid4())
    written = await store.insert_ledger_settlement(
      self.session,
      self.s.company_id,
      settlement_id=settlement_id,
      account_number=account,
      settled_by=self.s.user_id,
      entries=[{"journal_entry_id": i, "amount": a} for i, a in entries],
    )
    assert written.ok
    return settlement_id


@pytest_asyncio.fixture
async def facts(session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> Facts:
  return await Facts(session, tenant, monkeypatch).seed()


class TestSplitSkattekontoRow:
  async def test_dry_run_the_slices_are_the_open_amounts_the_primary_carries_the_event_sign_nothing_is_written(self, facts: Facts) -> None:
    assert await facts.split(facts.a76, facts.a77, dry_run=True) == {
      "ok": True,
      "slices": [{"journal_entry_id": facts.a76, "amount": -8}, {"journal_entry_id": facts.a77, "amount": 37}],
      "primary_journal_entry_id": facts.a77,
      "settlement_id": None,
    }
    assert facts.link.calls == []
    assert await facts.members() == []

  async def test_live_links_the_row_to_the_primary_with_its_remainder_then_settles_the_remainder_against_the_rest_on_1630(self, facts: Facts) -> None:
    r = await facts.split()
    assert (r["ok"], r["primary_journal_entry_id"]) == (True, facts.a77)
    args, kwargs = facts.link.calls[0]
    assert (args[1:], kwargs) == ((facts.s.company_id, facts.row, facts.a77), {"allow_remainder": True, "account": "1630"})
    assert [(str(m["journal_entry_id"]), m["amount"], m["account_number"], m["settled_by"], str(m["settlement_id"])) for m in await facts.members()] == [
      (facts.a77, 8, "1630", facts.s.user_id, r["settlement_id"]),
      (facts.a76, -8, "1630", facts.s.user_id, r["settlement_id"]),
    ]

  async def test_records_the_settlement_on_2012_for_an_enskild_firma_that_runs_the_skattekonto_there(self, facts: Facts) -> None:
    """PH 175. A live settlement of the same verifikat on 1630 is another account's and does not stop it."""
    await facts.settle((facts.a77, 8), (facts.a76, -8))
    r = await facts.split(account="2012")
    assert (r["ok"], r["primary_journal_entry_id"]) == (True, facts.a77)
    assert facts.status.calls[0][1] == {"account": "2012"}
    assert facts.link.calls[0][1] == {"allow_remainder": True, "account": "2012"}
    assert [m["account_number"] for m in await facts.members() if str(m["settlement_id"]) == r["settlement_id"]] == ["2012", "2012"]

  async def test_refuses_when_the_open_amounts_do_not_sum_exactly_to_the_event_and_writes_nothing(self, facts: Facts) -> None:
    facts.open_ledger({facts.a77: 37, facts.a76: -7.99})
    assert (await facts.split())["code"] == "PAIR_NOT_CLOSED"
    assert facts.link.calls == []
    assert await facts.members() == []

  async def test_refuses_a_verifikat_that_is_not_in_the_open_ledger_list(self, facts: Facts) -> None:
    facts.open_ledger({facts.a77: 37})
    assert (await facts.split())["code"] == "ENTRY_NOT_OPEN"

  async def test_refuses_a_verifikat_already_in_a_live_1630_settlement_and_names_it(self, facts: Facts) -> None:
    settlement_id = await facts.settle((facts.a76, -8))
    r = await facts.split()
    assert r["code"] == "ALREADY_SETTLED"
    assert settlement_id in r["message"]
    assert facts.status.calls == []

  async def test_refuses_a_linked_an_ignored_and_an_unknown_row(self, facts: Facts) -> None:
    for row, code in (
      (await facts.skv_row(je=UUID(facts.a77)), "ALREADY_LINKED"),
      (await facts.skv_row(ign=True), "ROW_IGNORED"),
      (str(uuid4()), "NOT_FOUND"),
    ):
      assert (await facts.split(row=row))["code"] == code

  async def test_refuses_a_makulerat_verifikat_and_one_the_company_does_not_have(self, facts: Facts) -> None:
    assert (await facts.split(facts.a77, str(uuid4())))["code"] == "ENTRY_NOT_FOUND"
    await reverse(facts.session, facts.s, UUID(facts.a76), 78, bank_lines(8, "1630"), on=APRIL_23)
    assert (await facts.split())["code"] == "ENTRY_REVERSED"

  async def test_refuses_one_verifikat_a_repeated_one_and_a_malformed_id_before_any_read(self, facts: Facts) -> None:
    async with failing_statements(facts.session, "skattekonto_transactions", "boom", "P0001"):
      for ids in ([facts.a77], [facts.a77, facts.a77], [facts.a77, "not-a-uuid"]):
        assert (await facts.split(*ids))["ok"] is False

  async def test_takes_staged_slices_only_while_they_still_equal_the_open_amounts(self, facts: Facts) -> None:
    def slices(a77: int, a76: int) -> list[dict[str, Any]]:
      return [{"journal_entry_id": facts.a77, "amount": a77}, {"journal_entry_id": facts.a76, "amount": a76}]

    assert (await facts.split(dry_run=True, allocations=slices(37, -8)))["ok"] is True
    assert (await facts.split(allocations=slices(30, -1)))["code"] == "PAIR_NOT_CLOSED"
    assert facts.link.calls == []

  async def test_a_lost_settlement_race_rolls_the_row_link_back_and_answers_link_race(self, facts: Facts, monkeypatch: pytest.MonkeyPatch) -> None:
    await facts.settle((facts.a76, -8))
    monkeypatch.setattr(store, "fetch_live_ledger_settlements", Recorder([]))
    assert (await facts.split())["code"] == "LINK_RACE"
    assert facts.unlink.calls[0][0][1:] == (facts.s.company_id, facts.row)
    assert len(await facts.members()) == 1


class TestReleaseAndUndo:
  async def test_stamps_the_live_1630_settlement_the_verifikat_is_in(self, facts: Facts) -> None:
    settlement_id = await facts.settle((facts.a77, 8), (facts.a76, -8))
    assert await release_skattekonto_settlement_of(facts.session, facts.s.company_id, facts.s.user_id, facts.a77) == settlement_id
    assert all(m["undone_at"] is not None and m["undone_by"] == facts.s.user_id for m in await facts.members())

  async def test_does_nothing_for_a_verifikat_in_no_settlement(self, facts: Facts) -> None:
    await facts.settle((facts.a76, -8))
    assert await release_skattekonto_settlement_of(facts.session, facts.s.company_id, facts.s.user_id, facts.a77) is None
    assert [m["undone_at"] for m in await facts.members()] == [None]

  async def test_undo_by_settlement_id_returns_its_verifikat_none_for_an_unknown_or_malformed_id(self, facts: Facts) -> None:
    settlement_id = await facts.settle((facts.a77, 8), (facts.a76, -8))

    async def undo(sid: str) -> dict[str, Any] | None:
      return await undo_skattekonto_settlement(facts.session, facts.s.company_id, facts.s.user_id, sid)

    undone = await undo(settlement_id)
    assert undone is not None
    assert (undone["settlement_id"], sorted(undone["journal_entry_ids"])) == (settlement_id, sorted([facts.a77, facts.a76]))
    assert await undo(settlement_id) is None
    assert await undo("nope") is None
