"""src/lib/reconciliation/__tests__/skattekonto-reconciliation.test.ts, on real rows. The TS mocked the 1630 line read
(fetchEntryLines), the balances (sumAccountBalance), the IB floor and the imported storno pairs; here the saldo
snapshot, the Skatteverket rows and every 1630 verifikat are in the database and the port's own reads run on them, so
each fixture's ledger is written once and the balances follow from it (the TS's `wholeLedger`). Where a TS fixture
queued balances its lines did not produce, the ledger here holds the verifikat that produce them (noted per case). The
assertions on the mocks' calls become spies on the port's reads. skatteverket's loadImportedStornoPairs is a stub: its
TS body (tests/reconciliation/fakes.py) runs, as the TS ran the real detector over the fixture's entries."""

import json
import re
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.reconciliation import skattekonto_reconciliation as skattekonto
from api.reconciliation.skattekonto_reconciliation import get_skattekonto_reconciliation_status
from api.skatteverket import service as skatteverket
from api.tests.fixtures.pg import Seeded, post
from api.tests.reconciliation import fakes
from api.tests.reconciliation.conftest import Recorder
from api.tests.reconciliation.rows import L, entry, fiscal_year
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TODAY = "2026-08-20"
FETCHED_AT = 1787198400000  # Date.UTC(2026, 7, 20, 4, 0, 0)
IB_DATE = "2026-01-01"


class Spy(Recorder):
  """Records each call and runs `real`."""

  def __init__(self, real: Any) -> None:
    super().__init__()
    self.real = real

  async def __call__(self, *args: Any, **kwargs: Any) -> Any:
    self.calls.append((args, kwargs))
    return await self.real(*args, **kwargs)


class Scene:
  """One fixture: names (the TS's ids, 'A190', 'r-agi') map to the rows' uuids and back."""

  def __init__(self, session: AsyncSession, s: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session = session
    self.s = s
    self.names: dict[str, str] = {}
    self.ids: dict[str, str] = {}
    self.periods: dict[int, UUID] = {2026: s.fiscal_period_id}
    self.sequence = 0
    self.sums = Spy(skattekonto.sum_account_balance)
    self.floor = Spy(skattekonto.find_opening_balance_floor)
    self.linked_before = Spy(skattekonto._sum_ledger_amount_for_entries)
    self.storno_pairs = Spy(fakes.load_imported_storno_pairs)
    monkeypatch.setattr(skattekonto, "sum_account_balance", self.sums)
    monkeypatch.setattr(skattekonto, "find_opening_balance_floor", self.floor)
    monkeypatch.setattr(skattekonto, "_sum_ledger_amount_for_entries", self.linked_before)
    monkeypatch.setattr(skatteverket, "load_imported_storno_pairs", self.storno_pairs)

  def next_id(self) -> UUID:
    """Ids ascending in creation order: the port reads rows by (date, id) and lines by id, as the TS did, and the TS
    fixtures' ids ('r-tax' before 'r-fee', 'line-A30-…' before 'line-A31-…') sort in the order the fixture lists them."""
    self.sequence += 1
    return UUID(f"{self.sequence:08x}-0000-4000-8000-{uuid4().hex[:12]}")

  def _remember(self, name: str, value: Any) -> str:
    self.ids[name] = str(value)
    self.names[str(value)] = name
    return str(value)

  def name(self, value: Any) -> str:
    return self.names.get(str(value), str(value))

  def names_of(self, items: list[dict[str, Any]]) -> list[str]:
    return [self.name(i["item_id"]) for i in items]

  async def snapshot(self, saldo: Any, fetched_at: int = FETCHED_AT) -> None:
    await self.snapshot_value({"saldo": {"saldoSkatteverket": saldo}, "fetchedAt": fetched_at})

  async def snapshot_value(self, value: Any) -> None:
    await self.session.execute(
      text("""
        INSERT INTO extension_data (company_id, user_id, extension_id, key, value)
        VALUES (:c, :u, 'skatteverket', 'skattekonto_balance_snapshot', CAST(:v AS jsonb))
      """),
      {"c": self.s.company_id, "u": self.s.user_id, "v": json.dumps(value)},
    )

  async def _period(self, on: date) -> UUID:
    if on.year not in self.periods:
      self.periods[on.year] = await fiscal_year(self.session, self.s, on.year)
    return self.periods[on.year]

  async def head(
    self,
    name: str,
    on: str,
    amounts: list[float | int] | None,
    *,
    counter: str = "2510",
    series: str = "A",
    source_type: str = "manual",
    description: str | None = None,
    reverses: str | None = None,
    status: str = "posted",
  ) -> str:
    """head(id, entry_date, overrides) with its 1630 lines (`amounts`, + debit / - credit) against `counter`; None
    books it on 1930/3001 only (a verifikat with no 1630 line)."""
    digits = re.sub(r"\D", "", name)
    number = int(digits) if digits and int(digits) else 9000 + len(self.ids)
    if amounts is None:
      lines = [L("1930", debit_amount=100), L("3001", credit_amount=100)]
    else:
      lines = [L("1630", debit_amount=Decimal(str(a))) if a > 0 else L("1630", credit_amount=Decimal(str(-a))) for a in amounts]
      total = sum((Decimal(str(a)) for a in amounts), Decimal(0))
      lines.append(L(counter, credit_amount=total) if total > 0 else L(counter, debit_amount=-total))
    d = date.fromisoformat(on)
    entry_id = await entry(
      self.session,
      self.s,
      number,
      [],
      on=d,
      source_type=source_type,
      series=series,
      description=description or f"Verifikat {name}",
      reverses_id=UUID(self.ids[reverses]) if reverses else None,
      fiscal_period_id=await self._period(d),
      status="draft",
    )
    for i, line in enumerate(lines):
      await self.session.execute(
        text("""
          INSERT INTO journal_entry_lines (id, journal_entry_id, account_number, debit_amount, credit_amount, sort_order)
          VALUES (:id, :je, :acct, :d, :c, :i)
        """),
        {
          "id": self.next_id(),
          "je": entry_id,
          "acct": line.account_number,
          "d": Decimal(str(line.debit_amount)),
          "c": Decimal(str(line.credit_amount)),
          "i": i,
        },
      )
    if status != "draft":
      await post(self.session, entry_id)
    return self._remember(name, entry_id)

  async def mark_reversed(self, name: str, by: str | None, *, status: str = "reversed") -> None:
    await self.session.execute(
      text("UPDATE journal_entries SET status = :st, reversed_by_id = :by WHERE id = :id"),
      {"st": status, "by": UUID(self.ids[by]) if by else None, "id": UUID(self.ids[name])},
    )

  async def storno_pair(self, original: str, reversal: str, on_original: str, on_reversal: str, amount: float = 1000) -> None:
    """correctEntry's storno: E1 (+amount on 1630) reversed by E2 (the mirror, source 'storno', reverses E1)."""
    await self.head(original, on_original, [amount])
    await self.head(reversal, on_reversal, [-amount], source_type="storno", reverses=original)
    await self.mark_reversed(original, reversal)

  async def row(
    self,
    name: str,
    on: str,
    belopp: float | int,
    *,
    status: str = "booked",
    linked: str | None = None,
    suggested: str | None = None,
    is_ignored: bool = False,
    forfallodatum: str | None = None,
  ) -> str:
    row_id = self.next_id()
    await self.session.execute(
      text("""
        INSERT INTO skattekonto_transactions (id, company_id, dedup_key, transaktionsdatum, forfallodatum, transaktionstext,
                                              belopp_skatteverket, status, journal_entry_id, suggested_journal_entry_id, is_ignored)
        VALUES (:id, :c, :k, :d, :due, :t, :a, :st, :je, :sug, :ign)
      """),
      {
        "id": row_id,
        "c": self.s.company_id,
        "k": f"{name}:{row_id}",
        "d": date.fromisoformat(on),
        "due": date.fromisoformat(forfallodatum) if forfallodatum else None,
        "t": f"Händelse {name}",
        "a": Decimal(str(belopp)),
        "st": status,
        "je": UUID(self.ids[linked]) if linked else None,
        "sug": UUID(self.ids[suggested]) if suggested else None,
        "ign": is_ignored,
      },
    )
    return self._remember(name, row_id)

  async def ib(self, amount: int) -> str:
    """Z1: the ingående balans on 1630, opening the 2026 fiscal year."""
    return await self.head("Z1", IB_DATE, [amount], counter="2099", series="Z", source_type="opening_balance")

  async def status(self, **window: Any) -> dict[str, Any]:
    result = await get_skattekonto_reconciliation_status(self.session, self.s.company_id, today=TODAY, **window)
    assert result is not None
    return result.as_dict()


@pytest.fixture
def scene(session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> Scene:
  return Scene(session, tenant, monkeypatch)


def sum_kwargs(scene: Scene) -> list[dict[str, Any]]:
  return [kwargs for _, kwargs in scene.sums.calls]


class TestGetSkattekontoReconciliationStatus:
  async def test_returns_none_when_the_company_has_neither_a_snapshot_nor_rows(self, scene: Scene) -> None:
    assert await get_skattekonto_reconciliation_status(scene.session, scene.s.company_id, today=TODAY) is None

  async def test_closes_the_identity_to_0_on_a_mixed_fixture_and_buckets_every_row_where_the_page_shows_it(self, scene: Scene) -> None:
    await scene.head("A190", "2026-07-12", [-9142])
    await scene.head("A214", "2026-08-11", [30000])
    await scene.head("A219", "2026-08-12", [-5447])
    # The TS dated A181 2026-06-30 yet served it in the window read with nothing before the history start; inside the
    # history (it starts 2026-07-01) is where the fixture puts it.
    await scene.head("A181", "2026-07-30", [12500])
    await scene.row("r-agi", "2026-07-12", -9142, linked="A190")
    await scene.row("r-71106", "2026-08-14", 71106)
    await scene.row("r-18", "2026-08-03", 18)
    await scene.row("r-moms", "2026-07-12", -35571)
    await scene.row("r-30000", "2026-08-12", 30000, suggested="A214")
    await scene.row("r-5447", "2026-08-12", -5447, suggested="A219")
    await scene.row("r-ign", "2026-07-01", -100, is_ignored=True)
    await scene.row("r-up", "2026-09-12", -5447, status="upcoming", forfallodatum="2026-09-12")
    await scene.snapshot(53395)

    s = await scene.status()

    assert (s["external_balance"], s["ledger_balance"], s["difference"]) == (53395, 27911, 25484)
    # saldo_at_start = 53 395 - (sum of all booked rows = 50 864) = 2 531; ledger before start = 0
    assert s["skattekonto"]["opening_difference"] == 2531
    assert s["unexplained_difference"] == 0
    assert (s["is_reconciled"], s["stale"]) == (False, False)

    assert s["counts"] == {"proposed": 2, "unmatched_external": 3, "unmatched_ledger": 3, "matched": 1, "ignored": 1}
    items = s["items"]
    assert sorted(scene.names_of(items["proposed"])) == ["r-30000", "r-5447"]
    assert items["proposed"][0]["proposal"]["journal_entry_id"] is not None
    assert re.search("exakt belopp", items["proposed"][0]["proposal"]["reasons"][0])
    assert sorted(scene.names_of(items["unmatched_external"])) == ["r-18", "r-71106", "r-moms"]
    assert sorted(scene.names_of(items["unmatched_ledger"])) == ["A181", "A214", "A219"]
    matched = items["matched"][0]
    assert (scene.name(matched["item_id"]), scene.name(matched["linked_journal_entry_id"]), matched["voucher_number"]) == ("r-agi", "A190", 190)
    assert scene.name(items["ignored"][0]["item_id"]) == "r-ign"
    assert len(items["upcoming"]) == 1
    assert s["skattekonto"]["upcoming_total"] == -5447

    by_key = {b["key"]: b for b in s["bridge"]}
    assert by_key["external_balance"]["amount"] == 53395
    assert (by_key["unmatched_external"]["amount"], by_key["unmatched_external"]["count"]) == (-60106, 5)
    assert by_key["unmatched_ledger"]["amount"] == 37053
    assert by_key["ignored"]["amount"] == 100
    assert by_key["opening_difference"]["amount"] == -2531
    assert by_key["ledger_balance"]["amount"] == 27911
    # The bridge lines sum to the ledger balance: saldo - unlinked - ignored + unlinked ledger - opening
    assert sum((b["amount"] for b in s["bridge"] if b["key"] != "ledger_balance"), Decimal(0)) == 27911

  async def test_carries_the_whole_group_on_a_combined_proposal_crm128(self, scene: Scene) -> None:
    await scene.head("A157", "2026-07-13", [-12225])
    await scene.row("r-tax", "2026-07-13", -4521, suggested="A157")
    await scene.row("r-fee", "2026-07-13", -7704, suggested="A157")
    await scene.snapshot(-12225)

    s = await scene.status()
    assert s["counts"]["proposed"] == 2
    for item in s["items"]["proposed"]:
      assert [scene.name(i) for i in item["proposal"]["external_ids"]] == ["r-tax", "r-fee"]
      assert item["proposal"]["confidence"] == 0.9
      assert re.search("summan av 2 händelser", item["proposal"]["reasons"][0])

  async def test_treats_a_link_to_a_reversed_entry_as_a_dead_link_and_the_storno_pair_nets_out_of_the_residual(self, scene: Scene) -> None:
    await scene.storno_pair("E1", "E2", "2026-08-01", "2026-08-02")
    await scene.row("r1", "2026-08-01", 1000, linked="E1")
    await scene.snapshot(1000)

    s = await scene.status()

    assert (s["counts"]["matched"], s["counts"]["unmatched_external"]) == (0, 1)
    dead = s["items"]["unmatched_external"][0]
    assert (scene.name(dead["item_id"]), dead["link_problem"]) == ("r1", "entry_reversed")
    assert "unmatch" in dead["actions"]
    assert s["counts"]["unmatched_ledger"] == 0
    assert (s["unexplained_difference"], s["difference"], s["is_reconciled"]) == (0, 1000, False)

  async def test_settles_a_complete_storno_pair_without_inventing_external_matches_or_older_work(self, scene: Scene) -> None:
    await scene.head("E1", "2026-08-01", [600, 400])
    await scene.head("E2", "2026-08-10", [-1000], source_type="storno", reverses="E1")
    await scene.mark_reversed("E1", "E2")
    await scene.head("E3", "2026-08-01", [1000])
    await scene.row("r1", "2026-08-01", 1000, linked="E3")
    await scene.snapshot(1000)

    s = await scene.status(window_from="2026-08-05")
    assert s["counts"] == {"proposed": 0, "unmatched_external": 0, "unmatched_ledger": 0, "matched": 1, "ignored": 0}
    assert s["items"]["unmatched_ledger"] == []
    assert s["older_unmatched_count"] == 0
    assert (s["ledger_balance"], s["unexplained_difference"], s["is_reconciled"]) == (1000, 0, True)

  @pytest.mark.parametrize(
    "case",
    [
      "unrelated equal and opposite entries",
      "a mismatched reversal amount",
      "a broken reciprocal link",
      "an original still posted",
      "a correction that is not a storno",
    ],
  )
  async def test_keeps_visible(self, scene: Scene, case: str) -> None:
    amount = -999.99 if case == "a mismatched reversal amount" else -1000
    # A posted entry is immutable, so the still-posted original takes reversed_by_id as a draft and is posted after.
    await scene.head("E1", "2026-08-01", [1000], status="draft" if case == "an original still posted" else "posted")
    if case == "unrelated equal and opposite entries":
      await scene.head("E2", "2026-08-02", [amount])
    elif case == "a broken reciprocal link":
      await scene.head("E0", "2026-07-01", None)  # the 'other' entry the reversal names
      await scene.head("E2", "2026-08-02", [amount], source_type="storno", reverses="E0")
      await scene.mark_reversed("E1", "E2")
    elif case == "an original still posted":
      await scene.head("E2", "2026-08-02", [amount], source_type="storno", reverses="E1")
      await scene.session.execute(
        text("UPDATE journal_entries SET reversed_by_id = :by WHERE id = :id"), {"by": UUID(scene.ids["E2"]), "id": UUID(scene.ids["E1"])}
      )
      await post(scene.session, UUID(scene.ids["E1"]))
    else:
      await scene.head("E2", "2026-08-02", [amount], source_type="manual" if case == "a correction that is not a storno" else "storno", reverses="E1")
      await scene.mark_reversed("E1", "E2")
    await scene.snapshot(0)

    s = await scene.status()
    assert s["counts"]["unmatched_ledger"] == 2
    assert len(s["items"]["unmatched_ledger"]) == 2
    assert (s["unexplained_difference"], s["is_reconciled"]) == (0, False)

  @pytest.mark.parametrize("remaining", ["E1", "E2"])
  async def test_keeps_the_half_visible_when_its_counterpart_is_outside_the_comparable_ledger_history(self, scene: Scene, remaining: str) -> None:
    # The counterpart exists but has no 1630 line, so the 1630 ledger never sees it.
    if remaining == "E1":
      await scene.head("E1", "2026-08-01", [1000])
      await scene.head("E2", "2026-08-01", None, source_type="storno", reverses="E1")
    else:
      await scene.head("E1", "2026-08-01", None)
      await scene.head("E2", "2026-08-01", [-1000], source_type="storno", reverses="E1")
    await scene.mark_reversed("E1", "E2")
    await scene.snapshot(0)

    s = await scene.status()
    assert scene.names_of(s["items"]["unmatched_ledger"]) == [remaining]
    assert s["counts"]["unmatched_ledger"] == 1
    assert (s["unexplained_difference"], s["is_reconciled"]) == (0, False)

  async def test_does_not_suppress_an_unmatched_original_when_the_reversal_has_a_live_external_link(self, scene: Scene) -> None:
    # The TS dated E1 a day before the only row (the history start) yet served it in the window read with nothing
    # before the start; the same day as the row keeps it inside the history.
    await scene.storno_pair("E1", "E2", "2026-08-02", "2026-08-02")
    await scene.row("r1", "2026-08-02", -1000, linked="E2")
    await scene.snapshot(-1000)

    s = await scene.status()
    assert scene.names_of(s["items"]["unmatched_ledger"]) == ["E1"]
    assert s["counts"]["matched"] == 1
    assert (s["unexplained_difference"], s["is_reconciled"]) == (0, False)

  async def test_marks_a_stale_snapshot_and_never_claims_reconciled_on_one(self, scene: Scene) -> None:
    await scene.snapshot(0, fetched_at=1782864000000)  # Date.UTC(2026, 6, 1)

    s = await scene.status()
    assert s["stale"] is True
    assert s["as_of"] == "2026-07-01T00:00:00.000Z"
    # Nothing open and the identity closes, but the data is 50 days old: reconciled is still true
    # (the state machine in the service reports it as stale; staleness is not a mismatch).
    assert s["is_reconciled"] is True

  async def test_flags_a_ledger_line_dated_within_5_days_of_the_snapshot_as_possibly_awaiting_skatteverket(self, scene: Scene) -> None:
    await scene.head("R1", "2026-08-18", [500])
    await scene.head("R2", "2026-07-01", [10])
    await scene.row("r1", "2026-07-01", 10)
    await scene.snapshot(0)

    s = await scene.status()
    by_name = {scene.name(i["item_id"]): i for i in s["items"]["unmatched_ledger"]}
    assert (by_name["R1"]["awaiting_external"], by_name["R2"]["awaiting_external"]) == (True, False)

  async def test_a_window_scopes_the_item_lists_only_older_unmatched_rows_are_counted_never_hidden(self, scene: Scene) -> None:
    await scene.head("O1", "2026-03-10", [700])
    await scene.row("r-old", "2026-03-01", 2000)
    await scene.row("r-new", "2026-08-10", 3000)
    await scene.snapshot(5000)

    s = await scene.status(window_from="2026-07-01", window_to="2026-08-31")
    assert scene.names_of(s["items"]["unmatched_external"]) == ["r-new"]
    assert s["items"]["unmatched_ledger"] == []
    assert (s["counts"]["unmatched_external"], s["counts"]["unmatched_ledger"]) == (2, 1)
    assert s["older_unmatched_count"] == 2
    # Totals are unwindowed: 5000 - 5000 (unlinked) + 700 (unlinked ledger) - opening(5000-5000-0=0) = 700 = ledger
    assert s["unexplained_difference"] == 0

  async def test_reports_a_failed_ledger_read_as_null_balances_and_a_null_residual_never_a_fabricated_0(
    self, scene: Scene, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await scene.row("r1", "2026-08-01", 1000)
    await scene.snapshot(1000)
    monkeypatch.setattr(skattekonto, "sum_account_balance", Recorder(None))

    s = await scene.status()
    assert s["ledger_read_failed"] is True
    assert (s["ledger_balance"], s["difference"], s["unexplained_difference"], s["is_reconciled"]) == (None, None, None, False)
    # The SKV side is still listed so the user can work.
    assert s["counts"]["unmatched_external"] == 1

  async def test_does_not_propose_an_entry_that_another_row_already_links_live(self, scene: Scene) -> None:
    await scene.head("E9", "2026-08-01", [1000])
    await scene.row("r-linked", "2026-08-01", 1000, linked="E9")
    await scene.row("r-open", "2026-08-01", 1000, suggested="E9")
    await scene.snapshot(2000)

    s = await scene.status()
    assert (s["counts"]["proposed"], s["counts"]["unmatched_external"]) == (0, 1)
    assert scene.name(s["items"]["unmatched_external"][0]["item_id"]) == "r-open"

  async def test_counts_an_entry_linked_from_before_the_history_start_inside_the_history_not_as_an_opening_difference(self, scene: Scene) -> None:
    # A payment booked on the bank date (01-21) that Skatteverket dates the day
    # after (01-22), which is also the first row we hold.
    await scene.head("A2", "2026-01-21", [2075])
    await scene.head("A98", "2026-08-17", [-2075])
    await scene.row("r-pay", "2026-01-22", 2075, linked="A2")
    await scene.row("r-moms", "2026-08-17", -2075, linked="A98")
    await scene.snapshot(0)

    s = await scene.status()
    # The window read [01-22, cutoff], then the read of the linked entry before it.
    assert [[scene.name(i) for i in call[0][2]] for call in scene.linked_before.calls] == [["A2"]]
    assert s["skattekonto"]["opening_difference"] == 0
    assert (s["unexplained_difference"], s["is_reconciled"]) == (0, True)
    assert all(b["key"] != "opening_difference" for b in s["bridge"])

  async def test_keeps_a_real_opening_difference_when_the_entry_before_the_history_start_is_not_linked(self, scene: Scene) -> None:
    await scene.head("E4", "2026-07-15", [500])  # the 500 the TS's balance before the start held, unlinked
    await scene.head("E5", "2026-08-01", [1000])
    await scene.row("r1", "2026-08-01", 1000, linked="E5")
    await scene.snapshot(1000)

    s = await scene.status()
    assert scene.linked_before.calls == []
    assert s["skattekonto"]["opening_difference"] == -500
    assert s["unexplained_difference"] == 0


class TestFlooredAtTheIngaendeBalansOn1630:
  """feedback 779638"""

  async def test_reads_the_ledger_from_the_ib_earlier_years_as_detail_plus_the_ib_are_the_huvudbok_once_not_twice(self, scene: Scene) -> None:
    # Earlier years imported as detail without IB entries (SIE), then the
    # IB that opens the current year: the detail nets to exactly the IB.
    await scene.head("V12", "2024-06-01", [5000], source_type="import")
    await scene.head("V10", "2025-04-05", [3000], source_type="import")
    await scene.head("V20", "2025-08-19", [-2000], source_type="import")
    await scene.ib(6000)
    await scene.head("A1", "2026-01-03", [1500])
    await scene.head("A2", "2026-03-12", [-500])
    await scene.row("r-2025a", "2025-04-05", 3000, linked="V10")
    await scene.row("r-2025b", "2025-08-19", -2000, linked="V20")
    await scene.row("r-2026a", "2026-01-03", 1500, linked="A1")
    await scene.row("r-2026b", "2026-03-12", -500, linked="A2")
    await scene.snapshot(7000)

    s = await scene.status()
    assert [c[0][1:] for c in scene.floor.calls] == [(scene.s.company_id, "1630", TODAY)]
    # Summed over all history the ledger said 13 000: the earlier years once
    # as detail and once more inside the IB.
    assert (s["ledger_balance"], s["difference"]) == (7000, 0)
    sk = s["skattekonto"]
    assert (sk["history_start"], sk["ledger_balance_before_start"], sk["opening_difference"]) == (IB_DATE, 6000, 0)
    assert s["unexplained_difference"] == 0
    assert s["counts"] == {"proposed": 0, "unmatched_external": 0, "unmatched_ledger": 0, "matched": 2, "ignored": 0}
    assert scene.names_of(s["items"]["matched"]) == ["r-2026a", "r-2026b"]
    assert s["items"]["unmatched_ledger"] == []
    assert all(b["key"] != "opening_difference" for b in s["bridge"])
    assert s["is_reconciled"] is True

  async def test_an_ib_only_company_skatteverket_rows_before_the_ib_leave_the_lists_and_the_ib_is_no_row_to_match(self, scene: Scene) -> None:
    await scene.ib(4000)
    await scene.head("A1", "2026-02-12", [-1000])
    # Last year's event: the IB carries it, no verifikat here books it.
    await scene.row("r-2025", "2025-11-10", 4000)
    await scene.row("r-2026", "2026-02-12", -1000, linked="A1")
    await scene.snapshot(3000)

    s = await scene.status()
    assert s["ledger_balance"] == 3000
    assert (s["skattekonto"]["history_start"], s["skattekonto"]["opening_difference"]) == (IB_DATE, 0)
    assert s["unexplained_difference"] == 0
    assert s["counts"] == {"proposed": 0, "unmatched_external": 0, "unmatched_ledger": 0, "matched": 1, "ignored": 0}
    assert s["is_reconciled"] is True

  async def test_counts_the_ib_and_what_was_booked_before_the_first_skatteverket_row_as_the_opening_balance(self, scene: Scene) -> None:
    await scene.ib(4000)
    await scene.head("A0", "2026-01-20", [500])
    await scene.head("A1", "2026-02-12", [-1000])
    await scene.row("r1", "2026-02-12", -1000, linked="A1")
    await scene.snapshot(3500)

    s = await scene.status()
    assert {"from_date": IB_DATE, "before_date": "2026-02-12"} in sum_kwargs(scene)
    sk = s["skattekonto"]
    assert (sk["history_start"], sk["ledger_balance_before_start"], sk["opening_difference"]) == ("2026-02-12", 4500, 0)
    assert (s["ledger_balance"], s["unexplained_difference"], s["is_reconciled"]) == (3500, 0, True)

  async def test_without_an_ib_both_sums_run_over_all_history_exactly_as_before(self, scene: Scene) -> None:
    await scene.head("A0", "2026-01-15", [2500])
    await scene.head("A1", "2026-02-12", [-1000])
    await scene.row("r1", "2026-02-12", -1000, linked="A1")
    await scene.snapshot(1500)

    s = await scene.status()
    assert sum_kwargs(scene) == [{"cutoff_date": TODAY}, {"before_date": "2026-02-12"}]
    sk = s["skattekonto"]
    assert s["ledger_balance"] == 1500
    assert (sk["history_start"], sk["ledger_balance_before_start"], sk["opening_difference"]) == ("2026-02-12", 2500, 0)
    assert s["is_reconciled"] is True

  async def test_keeps_a_row_dated_before_the_ib_with_the_verifikat_after_the_ib_that_it_links_to(self, scene: Scene) -> None:
    # Skatteverket pays out on 2025-12-30; the verifikat takes the bank date 2026-01-02.
    await scene.ib(4000)
    await scene.head("A1", "2026-01-02", [-2000])
    await scene.row("r-in", "2025-06-01", 4000)
    await scene.row("r-out", "2025-12-30", -2000, linked="A1")
    await scene.snapshot(2000)

    s = await scene.status()
    assert scene.names_of(s["items"]["matched"]) == ["r-out"]
    assert s["counts"]["unmatched_ledger"] == 0
    assert (s["skattekonto"]["opening_difference"], s["unexplained_difference"], s["is_reconciled"]) == (0, 0, True)

  async def test_a_row_linked_to_the_ib_verifikat_settles_it_once_not_also_in_the_opening_balance(self, scene: Scene) -> None:
    await scene.ib(4000)
    await scene.row("r1", IB_DATE, 4000, linked="Z1")
    await scene.snapshot(4000)

    s = await scene.status()
    assert s["counts"]["matched"] == 1
    assert (s["skattekonto"]["ledger_balance_before_start"], s["skattekonto"]["opening_difference"], s["unexplained_difference"]) == (0, 0, 0)

  async def test_reports_null_balances_when_the_ib_read_fails_never_an_unfloored_sum(self, scene: Scene, monkeypatch: pytest.MonkeyPatch) -> None:
    await scene.row("r1", "2026-08-01", 1000)
    await scene.snapshot(1000)
    monkeypatch.setattr(skattekonto, "find_opening_balance_floor", Recorder(RuntimeError("statement timeout")))

    s = await scene.status()
    assert scene.sums.calls == []
    assert s["ledger_read_failed"] is True
    assert (s["ledger_balance"], s["unexplained_difference"], s["is_reconciled"]) == (None, None, False)
    assert s["counts"]["unmatched_external"] == 1


class TestImportedAnnulmentPairs:
  async def pair(self, scene: Scene) -> None:
    await scene.head("V290", "2026-08-03", [-65484], counter="2650", series="V", source_type="import", description="Momsdebitering - Skatteverket")
    await scene.head(
      "V463", "2026-08-03", [65484], counter="2650", series="V", source_type="import", description="Annullering av V290: Momsdebitering - Skatteverket"
    )

  async def test_settles_an_imported_annulment_pair_the_way_it_settles_an_in_app_storno_pair(self, scene: Scene) -> None:
    await self.pair(scene)
    await scene.snapshot(0)

    s = await scene.status()
    assert [c[0][1:] for c in scene.storno_pairs.calls] == [(scene.s.company_id, "2026-08-03", "2026-08-03")]
    assert s["counts"]["unmatched_ledger"] == 0
    assert s["items"]["unmatched_ledger"] == []
    assert (s["ledger_balance"], s["unexplained_difference"], s["is_reconciled"]) == (0, 0, True)

  async def test_settles_neither_half_when_one_half_has_a_live_link(self, scene: Scene) -> None:
    await self.pair(scene)
    # A5 mirrors V463 too, but V290 is V463's annulment partner.
    await scene.head("A5", "2026-08-20", [-65484], counter="2650", source_type="import", description="Momsdebitering augusti")
    await scene.row("r1", "2026-08-03", -65484, linked="V290")
    await scene.snapshot(-65484)

    s = await scene.status()
    assert scene.storno_pairs.calls
    assert scene.names_of(s["items"]["unmatched_ledger"]) == ["V463", "A5"]
    assert (s["unexplained_difference"], s["is_reconciled"]) == (0, False)

  async def test_keeps_a_same_day_mirror_of_two_entries_made_here_listed_only_imported_pairs_settle(self, scene: Scene) -> None:
    # Anchored by the date, so the content detector pairs them, but an
    # entry made here is corrected through storno, never by a bare mirror.
    await scene.head("A30", "2026-04-10", [5000], counter="1930", description="Inbetalning till skattekontot")
    await scene.head("A31", "2026-04-10", [-5000], counter="1930", description="Utbetalning från skattekontot")
    await scene.snapshot(0)

    s = await scene.status()
    assert scene.names_of(s["items"]["unmatched_ledger"]) == ["A30", "A31"]
    assert (s["counts"]["unmatched_ledger"], s["is_reconciled"]) == (2, False)

  async def test_keeps_a_payment_and_a_later_refund_of_the_same_amount_listed_a_mirror_without_an_anchor(self, scene: Scene) -> None:
    await scene.head("A10", "2026-03-01", [5000], counter="1930", source_type="import", description="Inbetalning till skattekontot")
    await scene.head("A20", "2026-03-20", [-5000], counter="1930", source_type="import", description="Utbetalning från skattekontot")
    await scene.snapshot(0)

    s = await scene.status()
    assert [c[0][1:] for c in scene.storno_pairs.calls] == [(scene.s.company_id, "2026-03-01", "2026-03-20")]
    assert scene.names_of(s["items"]["unmatched_ledger"]) == ["A10", "A20"]
    assert (s["counts"]["unmatched_ledger"], s["unexplained_difference"], s["is_reconciled"]) == (2, 0, False)


class TestSnapshotSaldoReadAsJsNumber:
  """readSnapshot: `Number(value.saldo?.saldoSkatteverket)`, kept when finite. Not a TS case: pins the coercion."""

  @pytest.mark.parametrize(
    ("saldo", "expected"),
    [(None, 0), ("", 0), ("  ", 0), (True, 1), (False, 0), ([5], 5), ([], 0), (" 12.345 ", Decimal("12.35")), ("0x10", 16), (-1.005, Decimal("-1"))],
  )
  async def test_keeps_a_finite_saldo(self, scene: Scene, saldo: Any, expected: Any) -> None:
    await scene.snapshot(saldo)
    s = await scene.status()
    assert s["external_balance"] == expected

  @pytest.mark.parametrize(
    "value",
    [
      {"saldo": {}, "fetchedAt": FETCHED_AT},
      {"saldo": None, "fetchedAt": FETCHED_AT},
      {"saldo": "5", "fetchedAt": FETCHED_AT},
      {"saldo": {"saldoSkatteverket": "1,5"}, "fetchedAt": FETCHED_AT},
      {"saldo": {"saldoSkatteverket": {}}, "fetchedAt": FETCHED_AT},
      {"saldo": {"saldoSkatteverket": [1, 2]}, "fetchedAt": FETCHED_AT},
      {"saldo": {"saldoSkatteverket": "Infinity"}, "fetchedAt": FETCHED_AT},
    ],
  )
  async def test_drops_a_saldo_that_is_not_a_finite_number(self, scene: Scene, value: Any) -> None:
    await scene.snapshot_value(value)
    assert await get_skattekonto_reconciliation_status(scene.session, scene.s.company_id, today=TODAY) is None
