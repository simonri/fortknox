"""src/lib/reconciliation/__tests__/skattekonto-reconciliation.test.ts, on real rows. The TS mocked the 1630 line read
(fetchEntryLines), the balances (sumAccountBalance), the IB floor and the imported storno pairs; here the saldo
snapshot, the Skatteverket rows and every 1630 verifikat are in the database and the port's own reads run on them, so
each fixture's ledger is written once and the balances follow from it (the TS's `wholeLedger`). Where a TS fixture
queued balances its lines did not produce, the ledger here holds the verifikat that produce them (noted per case). The
assertions on the mocks' calls become spies on the port's reads. skatteverket's loadImportedStornoPairs is a stub: its
TS body (tests/reconciliation/fakes.py) runs, as the TS ran the real detector over the fixture's entries. The
connection state is a stub too, replaced as the TS mocked it: connected unless a case says otherwise."""

import json
import re
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.reconciliation import skattekonto_reconciliation as skattekonto
from api.reconciliation.skattekonto_reconciliation import DatedAmount, LedgerCoverPoint, find_ledger_cover_point, get_skattekonto_reconciliation_status
from api.skatteverket import service as skatteverket
from api.tests.fixtures.pg import Seeded, post
from api.tests.port_manifest import behind_pin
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
    self.linked_before = Spy(skattekonto._fetch_entry_ids_on_account)
    self.storno_pairs = Spy(fakes.load_imported_storno_pairs)
    monkeypatch.setattr(skattekonto, "sum_account_balance", self.sums)
    monkeypatch.setattr(skattekonto, "find_opening_balance_floor", self.floor)
    monkeypatch.setattr(skattekonto, "_fetch_entry_ids_on_account", self.linked_before)
    self.connection = Recorder("connected")
    monkeypatch.setattr(skatteverket, "load_imported_storno_pairs", self.storno_pairs)
    monkeypatch.setattr(skatteverket, "read_skatteverket_connection", self.connection)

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
    account: str = "1630",
  ) -> str:
    """head(id, entry_date, overrides) with its 1630 lines (`account`; `amounts`, + debit / - credit) against `counter`; None
    books it on 1930/3001 only (a verifikat with no 1630 line)."""
    digits = re.sub(r"\D", "", name)
    number = int(digits) if digits and int(digits) else 9000 + len(self.ids)
    if amounts is None:
      lines = [L("1930", debit_amount=100), L("3001", credit_amount=100)]
    else:
      lines = [L(account, debit_amount=Decimal(str(a))) if a > 0 else L(account, credit_amount=Decimal(str(-a))) for a in amounts]
      total = sum((Decimal(str(a)) for a in amounts), Decimal(0))
      if total != 0:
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

  async def settle(self, *members: tuple[str, int]) -> str:
    """One live settlement on 1630 over the named verifikat, each with the amount it was settled at."""
    settlement_id = str(uuid4())
    for name, amount in members:
      await self.session.execute(
        text("""
          INSERT INTO account_reconciliation_settlements (company_id, settlement_id, account_number, journal_entry_id, amount, settled_by)
          VALUES (:c, :s, '1630', :je, :a, :u)
        """),
        {"c": self.s.company_id, "s": settlement_id, "je": UUID(self.ids[name]), "a": amount, "u": self.s.user_id},
      )
    return settlement_id

  async def status(self, *, today: str = TODAY, **window: Any) -> dict[str, Any]:
    result = await get_skattekonto_reconciliation_status(self.session, self.s.company_id, today=today, **window)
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
    assert [b["key"] for b in s["bridge"]].count("ledger_balance") == 0
    assert next(b["amount"] for b in s["bridge"] if b["key"] == "external_balance") == 1000

  async def test_without_a_saldo_from_skatteverket_no_balance_line_no_difference_never_reconciled(self, scene: Scene) -> None:
    """crm#1701: rows from a file import and no saldo ever fetched. The bridge read "Saldo hos Skatteverket 0 kr"."""
    await scene.row("r1", "2026-08-01", -500)

    s = await scene.status()
    assert s["external_balance"] is None
    assert s["skattekonto"]["fetched_at"] is None
    assert (s["difference"], s["unexplained_difference"], s["is_reconciled"]) == (None, None, False)
    keys = {b["key"]: b["amount"] for b in s["bridge"]}
    assert "external_balance" not in keys
    assert keys["ledger_balance"] == 0
    # The rows stay listed so they can still be booked or matched.
    assert s["counts"]["unmatched_external"] == 1

  async def test_without_a_connection_a_stored_saldo_is_no_reading_the_reason_says_why(self, scene: Scene) -> None:
    """crm#1701: the connection is gone but its last saldo (0 kr) is still stored."""
    scene.connection.result = "not_connected"
    await scene.row("r1", "2026-08-01", -500)
    await scene.snapshot(0)

    s = await scene.status()
    assert [c[0][1:] for c in scene.connection.calls] == [(scene.s.company_id,)]
    sk = s["skattekonto"]
    assert (s["external_balance"], sk["saldo_skatteverket"], sk["saldo_missing_reason"], sk["fetched_at"]) == (None, None, "not_connected", None)
    assert (s["difference"], s["unexplained_difference"], s["is_reconciled"]) == (None, None, False)
    assert all(b["key"] != "external_balance" for b in s["bridge"])
    assert s["counts"]["unmatched_external"] == 1

  async def test_without_a_connection_rows_or_a_readable_saldo_not_configured(self, scene: Scene) -> None:
    scene.connection.result = "not_connected"
    await scene.snapshot(0)
    assert await get_skattekonto_reconciliation_status(scene.session, scene.s.company_id, today=TODAY) is None

  async def test_connected_the_saldo_stands_and_no_reason_is_given_never_fetched_says_not_fetched(self, scene: Scene) -> None:
    await scene.row("r1", "2026-08-01", -500)
    never_fetched = await scene.status()
    assert (never_fetched["external_balance"], never_fetched["skattekonto"]["saldo_missing_reason"]) == (None, "not_fetched")

    await scene.snapshot(-500)
    s = await scene.status()
    assert (s["external_balance"], s["skattekonto"]["saldo_missing_reason"]) == (-500, None)
    assert next(b["amount"] for b in s["bridge"] if b["key"] == "external_balance") == -500

  async def test_an_unknown_connection_keeps_the_stored_saldo(self, scene: Scene) -> None:
    scene.connection.result = "unknown"
    await scene.row("r1", "2026-08-01", -500)
    await scene.snapshot(-500)
    s = await scene.status()
    assert (s["external_balance"], s["skattekonto"]["saldo_missing_reason"]) == (-500, None)

  async def test_a_raised_connection_read_keeps_the_stored_saldo(self, scene: Scene, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(skatteverket, "read_skatteverket_connection", Recorder(RuntimeError("network")))
    await scene.row("r1", "2026-08-01", -500)
    await scene.snapshot(-500)
    assert (await scene.status())["external_balance"] == -500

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

  @behind_pin("files", "src/lib/reconciliation/gl-balance.ts", "the floor skips a cancelling IB pair (account_ib_floor)")
  async def test_a_cancelling_ib_pair_is_no_floor_the_ledger_balance_is_the_full_history_huvudbok_sum(self, scene: Scene) -> None:
    """Agent feedback seq 897389: a duplicated SIE IB and the entry undoing it, both opening_balance on one fiscal-year
    start, net to 0 on 1630. The floor stopped at them and dropped every earlier year."""
    await scene.head("H1", "2018-05-02", [6000], source_type="import")
    await scene.head("H2", "2020-11-12", [-1500], source_type="import")
    await scene.head("M1", "2021-01-01", [4000], source_type="opening_balance", series="M")
    await scene.head("M2", "2021-01-01", [-4000], source_type="opening_balance", series="M")
    await scene.head("A1", "2024-02-01", [500])
    await scene.head("A2", "2025-04-05", [3000])
    await scene.head("A3", "2026-03-01", [-1000])
    await scene.row("r1", "2025-04-05", 3000, linked="A2")
    await scene.row("r2", "2026-03-01", -1000, linked="A3")
    await scene.snapshot(7000)

    s = await scene.status()
    assert {"cutoff_date": TODAY} in sum_kwargs(scene)
    assert (s["ledger_balance"], s["difference"]) == (7000, 0)
    sk = s["skattekonto"]
    assert (sk["history_start"], sk["ledger_balance_before_start"], sk["opening_difference"]) == ("2025-04-05", 5000, 0)
    assert (s["unexplained_difference"], s["is_reconciled"]) == (0, True)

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
    assert [c[0][1:] for c in scene.storno_pairs.calls] == [(scene.s.company_id, "2026-08-03", "2026-08-03", "1630")]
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
    assert [c[0][1:] for c in scene.storno_pairs.calls] == [(scene.s.company_id, "2026-03-01", "2026-03-20", "1630")]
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


def money(amount: str | int | float) -> Decimal:
  return Decimal(str(amount))


class TestOpenRowsBeforeTheHistoryStart:
  """crm#1153 / crm#1155: a company migrated by SIE. Last year is in the ledger as imported verifikat, this year opens
  with an IB on 1630, and the Skatteverket rows from last year were never linked. The IB carries them, so they belong
  to no bridge figure and no count; they are listed so an agent can find them."""

  PRIOR = (("p1", "2025-03-12", 1200, "V1"), ("p2", "2025-06-12", -800, "V2"), ("p3", "2025-09-12", 300, "V3"))

  async def ledger(self, scene: Scene, variant: str = "open", *, suggested: bool = False) -> None:
    """The same company three ways: last year's rows open, ignored, or linked to the imported verifikat that hold them.
    Saldo 3 750 against a 1630 balance of 3 000: one unbooked row this year (500) and an opening difference of 250."""
    for _, on, amount, voucher in self.PRIOR:
      await scene.head(voucher, on, [amount], source_type="import")
    await scene.ib(4000)
    await scene.head("A1", "2026-02-12", [-1000])
    for name, on, amount, voucher in self.PRIOR:
      await scene.row(
        name,
        on,
        amount,
        is_ignored=variant == "ignored",
        linked=voucher if variant == "linked" else None,
        # What the sync's matcher leaves on an open row: the imported twin.
        suggested=voucher if suggested else None,
      )
    await scene.row("r1", "2026-02-12", -1000, linked="A1")
    await scene.row("r2", "2026-03-12", 500)
    await scene.snapshot(3750)

  def bridge_figures(self, s: dict[str, Any]) -> dict[str, Any]:
    """Everything the page and the bridge read: all of the status but the new listing."""
    return {
      **s,
      "items": {k: v for k, v in s["items"].items() if k != "before_history"},
      "skattekonto": {k: v for k, v in s["skattekonto"].items() if not k.startswith("before_history")},
    }

  async def test_lists_them_with_the_flag_outside_every_count_and_the_bridge_reads_as_before(self, scene: Scene) -> None:
    await self.ledger(scene)
    s = await scene.status()
    listed = s["items"]["before_history"]
    assert scene.names_of(listed) == ["p1", "p2", "p3"]
    assert {k: v for k, v in listed[0].items() if k not in ("item_id", "description", "currency", "proposal")} == {
      "item_type": "skattekonto_transaction",
      "side": "external",
      "bucket": "before_history",
      "date": "2025-03-12",
      "amount": 1200,
      "before_history": True,
      "linked_journal_entry_id": None,
      "actions": ["match", "ignore"],
    }
    sk = s["skattekonto"]
    assert (sk["before_history_count"], sk["before_history_total"]) == (3, 700)

    assert (sk["history_start"], sk["ledger_balance_before_start"], sk["opening_difference"]) == (IB_DATE, 4000, 250)
    assert (s["ledger_balance"], s["difference"], s["unexplained_difference"]) == (3000, 750, 0)
    assert s["counts"] == {"proposed": 0, "unmatched_external": 1, "unmatched_ledger": 0, "matched": 1, "ignored": 0}
    assert scene.names_of(s["items"]["unmatched_external"]) == ["r2"]
    assert s["items"]["ignored"] == []
    assert s["older_unmatched_count"] == 0
    assert [(b["key"], b["amount"], b["count"]) for b in s["bridge"]] == [
      ("external_balance", 3750, None),
      ("unmatched_external", -500, 1),
      ("unmatched_ledger", 0, 0),
      ("opening_difference", -250, None),
      ("ledger_balance", 3000, None),
    ]
    assert (s["is_reconciled"], s["cover"]) == (False, None)

  async def test_ignoring_them_or_linking_them_to_the_imported_verifikat_moves_no_figure_only_the_listing_empties(self, scene: Scene) -> None:
    await self.ledger(scene)
    before = self.bridge_figures(await scene.status())
    link = "(SELECT id FROM journal_entries je WHERE je.company_id = :c AND je.entry_date = transaktionsdatum)"
    for change in ("is_ignored = true", f"is_ignored = false, journal_entry_id = {link}"):
      await scene.session.execute(
        text(f"UPDATE skattekonto_transactions SET {change} WHERE company_id = :c AND transaktionsdatum < '2026-01-01'"), {"c": scene.s.company_id}
      )
      s = await scene.status()
      assert s["items"]["before_history"] == []
      assert (s["skattekonto"]["before_history_count"], s["skattekonto"]["before_history_total"]) == (0, 0)
      assert self.bridge_figures(s) == before

  async def test_carries_the_standing_proposal_the_imported_verifikat_that_holds_the_event_so_it_can_be_linked(self, scene: Scene) -> None:
    await self.ledger(scene, suggested=True)
    s = await scene.status()
    listed = s["items"]["before_history"]
    assert [(scene.name(i["item_id"]), scene.name(i["proposal"]["journal_entry_id"])) for i in listed] == [("p1", "V1"), ("p2", "V2"), ("p3", "V3")]
    assert (listed[0]["proposal"]["entry_date"], listed[0]["proposal"]["entry_status"]) == ("2025-03-12", "posted")
    # Display only: the bridge is the one without proposals.
    await scene.session.execute(text("UPDATE skattekonto_transactions SET suggested_journal_entry_id = NULL WHERE company_id = :c"), {"c": scene.s.company_id})
    assert self.bridge_figures(s) == self.bridge_figures(await scene.status())

  async def test_does_not_offer_a_verifikat_another_row_already_links_to(self, scene: Scene) -> None:
    await scene.head("V1", "2025-03-12", [1200], source_type="import")
    await scene.ib(4000)
    await scene.head("A1", "2026-02-12", [-1000])
    await scene.row("p1", "2025-03-12", 1200, linked="V1")
    await scene.row("p1b", "2025-03-13", 1200, suggested="V1")
    await scene.row("r1", "2026-02-12", -1000, linked="A1")
    await scene.snapshot(3000)
    s = await scene.status()
    assert [(scene.name(i["item_id"]), i["proposal"]) for i in s["items"]["before_history"]] == [("p1b", None)]

  async def test_a_window_scopes_the_listing_never_the_count_and_adds_nothing_to_older_unmatched_count(self, scene: Scene) -> None:
    await self.ledger(scene)
    s = await scene.status(window_from="2026-01-01", window_to="2026-12-31")
    assert s["items"]["before_history"] == []
    assert (s["skattekonto"]["before_history_count"], s["skattekonto"]["before_history_total"]) == (3, 700)
    assert (s["older_unmatched_count"], s["counts"]["unmatched_external"]) == (0, 1)

  async def test_without_an_ib_the_history_starts_at_the_first_row_so_nothing_is_before_it(self, scene: Scene) -> None:
    await scene.row("p1", "2025-03-12", 1200)
    await scene.row("p2", "2025-06-12", -500)
    await scene.snapshot(700)
    s = await scene.status()
    assert s["skattekonto"]["history_start"] == "2025-03-12"
    assert s["items"]["before_history"] == []
    assert (s["skattekonto"]["before_history_count"], s["counts"]["unmatched_external"]) == (0, 2)


TODAY_2027 = "2027-01-20"
FETCHED_2027 = 1800417600000  # Date.UTC(2027, 0, 20, 4, 0, 0)
YEAR_LINES = [600000, -240000, -191500.5, -130400, -212.25]
YEAR_NET = money("37887.25")


def _year_events() -> list[tuple[str, str, Decimal]]:
  """45 events from 2 April to 28 December: five per month, payments in and charges out."""
  events: list[tuple[str, str, Decimal]] = []
  for month in range(4, 13):
    days = ["02", "12", "14", "20", "26"] if month == 4 else ["03", "12", "14", "20", "28"]
    amounts = [money(50000), money(-20000), money("-15958.25"), money("-10866.5"), money("-17.75") - month]
    events += [(f"ev-{month:02d}-{i}", f"2026-{month:02d}-{days[i]}", amount) for i, amount in enumerate(amounts)]
  return events


EVENTS = _year_events()
EVENTS_TOTAL = sum((amount for _, _, amount in EVENTS), Decimal(0))
# What the verifikat holds beyond the fetched events: January to March.
BEFORE_HISTORY = YEAR_NET - EVENTS_TOTAL


class TestASummarisedYearEndVerifikat:
  """crm#1043: the fetched history starts mid-year (Skatteverket returns a limited window), and the whole year's
  skattekonto is booked as ONE summarised verifikat dated 31 December, one 1630 line per counter account."""

  async def year(self, scene: Scene, *, linked: int = 0, extra: tuple[str, str, int] | None = None) -> dict[str, Any]:
    """The status with the first `linked` events linked to B1. The books agree with Skatteverket: the saldo is what
    1630 says (plus `extra`, a row not in the ledger)."""
    await scene.head("B1", "2026-12-31", list(YEAR_LINES), source_type="import", series="B", description="Skattekonto 2026")
    for i, (name, on, amount) in enumerate(EVENTS):
      await scene.row(name, on, float(amount), linked="B1" if i < linked else None)
    if extra:
      await scene.row(*extra)
    await scene.snapshot(float(YEAR_NET + (extra[2] if extra else 0)), FETCHED_2027)
    return await scene.status(today=TODAY_2027)

  async def test_fixture_45_events_from_early_april_whose_sum_differs_from_the_verifikat_by_the_unfetched_months(self) -> None:
    assert len(EVENTS) == 45
    assert EVENTS[0][1] == "2026-04-02"
    assert sum(money(a) for a in YEAR_LINES) == YEAR_NET
    assert BEFORE_HISTORY != 0

  async def test_before_linking_the_bridge_says_the_events_are_already_in_the_ledger(self, scene: Scene) -> None:
    s = await self.year(scene)
    assert (s["external_balance"], s["ledger_balance"], s["difference"], s["unexplained_difference"]) == (YEAR_NET, YEAR_NET, 0, 0)
    assert s["skattekonto"]["history_start"] == "2026-04-02"
    assert (s["counts"]["unmatched_external"], s["counts"]["unmatched_ledger"], s["counts"]["matched"]) == (45, 1, 0)
    [voucher] = s["items"]["unmatched_ledger"]
    assert (scene.name(voucher["item_id"]), voucher["amount"]) == ("B1", YEAR_NET)
    assert "partially_linked" not in voucher
    # The ticket's own arithmetic: the events plus the opening difference are the verifikat's net.
    assert s["skattekonto"]["opening_difference"] == BEFORE_HISTORY

    # 1630 already equals Skatteverket at 31 December although 45 events are unbooked: they are inside the verifikat.
    cover = s["cover"]
    assert (cover["through_date"], cover["kind"], cover["event_count"]) == ("2026-12-31", "ledger_agrees", 45)
    assert (cover["event_total"], cover["entry_total"]) == (EVENTS_TOTAL, YEAR_NET)
    assert sorted(scene.name(i) for i in cover["event_ids"]) == sorted(name for name, _, _ in EVENTS)
    assert cover["entries"] == [
      {
        "journal_entry_id": scene.ids["B1"],
        "voucher_number": 1,
        "voucher_series": "B",
        "entry_date": "2026-12-31",
        "description": "Skattekonto 2026",
        "status": "posted",
        "open_amount": YEAR_NET,
      }
    ]
    assert s["skattekonto"]["covered"] == {
      "through_date": "2026-12-31",
      "kind": "ledger_agrees",
      "event_count": 45,
      "event_total": EVENTS_TOTAL,
      "journal_entry_ids": [scene.ids["B1"]],
      "entry_count": 1,
    }
    assert all(i["covered_by_ledger"] is True for i in s["items"]["unmatched_external"])

  async def test_after_linking_the_45_events_unexplained_is_unchanged_and_the_verifikat_keeps_the_opening_difference_as_remainder(self, scene: Scene) -> None:
    before = await self.year(scene)
    await scene.session.execute(
      text("UPDATE skattekonto_transactions SET journal_entry_id = :je WHERE company_id = :c"), {"je": UUID(scene.ids["B1"]), "c": scene.s.company_id}
    )
    after = await scene.status(today=TODAY_2027)

    # What left the Skatteverket side left the ledger side by the same amount.
    assert after["unexplained_difference"] == 0
    for key in ("unexplained_difference", "difference", "external_balance", "ledger_balance"):
      assert after[key] == before[key]
    assert after["skattekonto"]["opening_difference"] == before["skattekonto"]["opening_difference"]

    assert after["counts"] == {"proposed": 0, "unmatched_external": 0, "unmatched_ledger": 1, "matched": 45, "ignored": 0}
    assert after["items"]["unmatched_external"] == []
    [remainder] = after["items"]["unmatched_ledger"]
    assert (scene.name(remainder["item_id"]), remainder["bucket"], remainder["amount"]) == ("B1", "unmatched_ledger", BEFORE_HISTORY)
    assert remainder["partially_linked"] == {"entry_amount": YEAR_NET, "linked_amount": EVENTS_TOTAL, "linked_count": 45}
    assert remainder["actions"] == ["review", "match"]
    # The remainder IS the opening difference: the January to March events.
    assert remainder["amount"] == after["skattekonto"]["opening_difference"]

    by_key = {b["key"]: b for b in after["bridge"]}
    assert (by_key["unmatched_external"]["amount"], by_key["unmatched_external"]["count"]) == (0, 0)
    assert (by_key["unmatched_ledger"]["amount"], by_key["unmatched_ledger"]["count"]) == (BEFORE_HISTORY, 1)
    assert by_key["opening_difference"]["amount"] == -BEFORE_HISTORY
    assert sum(b["amount"] for b in after["bridge"] if b["key"] != "ledger_balance") == YEAR_NET
    # Nothing is left to book, so nothing is covered any more.
    assert (after["cover"], after["skattekonto"]["covered"]) == (None, None)

  async def test_linking_half_of_the_events_moves_both_sides_by_the_same_amount_and_the_rest_stay_covered(self, scene: Scene) -> None:
    s = await self.year(scene, linked=20)
    half = sum((amount for _, _, amount in EVENTS[:20]), Decimal(0))
    assert s["unexplained_difference"] == 0
    assert (s["counts"]["unmatched_external"], s["counts"]["matched"], s["counts"]["unmatched_ledger"]) == (25, 20, 1)
    [voucher] = s["items"]["unmatched_ledger"]
    assert voucher["amount"] == YEAR_NET - half
    assert voucher["partially_linked"] == {"entry_amount": YEAR_NET, "linked_amount": half, "linked_count": 20}
    # The cover is invariant under linking: the 25 left are still inside the verifikat.
    assert (s["cover"]["through_date"], s["cover"]["kind"], s["cover"]["event_count"]) == ("2026-12-31", "ledger_agrees", 25)

  async def test_an_event_after_the_verifikat_that_is_really_unbooked_is_not_covered_and_does_not_uncover_the_45(self, scene: Scene) -> None:
    s = await self.year(scene, extra=("ev-new", "2027-01-12", -4321))
    # Unbooked and not in the ledger: the difference is the new event.
    assert (s["difference"], s["unexplained_difference"]) == (-4321, 0)
    assert (s["cover"]["through_date"], s["cover"]["kind"], s["cover"]["event_count"]) == ("2026-12-31", "ledger_agrees", 45)
    assert scene.ids["ev-new"] not in s["cover"]["event_ids"]
    fresh = next(i for i in s["items"]["unmatched_external"] if i["item_id"] == scene.ids["ev-new"])
    assert "covered_by_ledger" not in fresh


class TestALinkExplainsExactlyTheLinkedRows:
  """One rule for every link: it explains exactly the linked rows, the rest stays on the ledger side."""

  async def test_an_exact_link_leaves_nothing_behind_no_remainder_row_nothing_covered(self, scene: Scene) -> None:
    await scene.head("A5", "2026-08-03", [1000])
    await scene.row("r1", "2026-08-03", 1000, linked="A5")
    await scene.snapshot(1000)
    s = await scene.status()
    assert s["counts"] == {"proposed": 0, "unmatched_external": 0, "unmatched_ledger": 0, "matched": 1, "ignored": 0}
    assert s["items"]["unmatched_ledger"] == []
    assert (s["unexplained_difference"], s["is_reconciled"]) == (0, True)
    assert (s["cover"], s["skattekonto"]["covered"]) == (None, None)

  async def test_a_verifikat_held_by_a_row_the_comparison_does_not_count_yet_stays_open_whole_and_names_the_holder(self, scene: Scene) -> None:
    """crm#1846: the list said "unmatched" and a link answered ALREADY_LINKED, with no row to be seen. An upcoming row
    booked ahead holds its verifikat without counting in the comparison; the verifikat now says so."""
    await scene.head("A8", "2026-08-12", [-5000])
    await scene.row("r-open", "2026-08-12", -5000)
    await scene.row("r-up", "2026-09-12", -5000, status="upcoming", forfallodatum="2026-09-12", linked="A8")
    await scene.snapshot(-5000)
    s = await scene.status()
    # The bridge is as before: one open event, one open verifikat, nothing unexplained.
    assert (s["counts"]["unmatched_external"], s["counts"]["unmatched_ledger"], s["counts"]["matched"]) == (1, 1, 0)
    assert s["unexplained_difference"] == 0
    [voucher] = s["items"]["unmatched_ledger"]
    assert (scene.name(voucher["item_id"]), voucher["amount"]) == ("A8", -5000)
    assert voucher["held_by_uncounted_rows"] == {"count": 1, "amount": -5000, "external_ids": [scene.ids["r-up"]]}
    assert "partially_linked" not in voucher
    [upcoming] = s["items"]["upcoming"]
    assert (scene.name(upcoming["item_id"]), scene.name(upcoming["linked_journal_entry_id"])) == ("r-up", "A8")

  async def test_a_counted_link_is_never_repeated_as_a_holder(self, scene: Scene) -> None:
    await scene.head("M1", "2026-08-12", [-8000, -9000], series="M")
    await scene.row("r1", "2026-08-12", -8000, linked="M1")
    await scene.snapshot(-8000)
    [voucher] = (await scene.status())["items"]["unmatched_ledger"]
    assert (scene.name(voucher["item_id"]), voucher["amount"]) == ("M1", -9000)
    assert "held_by_uncounted_rows" not in voucher

  async def test_a_row_matched_on_one_of_several_1630_lines_the_other_lines_are_listed_as_the_remainder(self, scene: Scene) -> None:
    # Imported monthly verifikat with three lines on 1630; only the F-skatt line has a linked row. Before crm#1043 the
    # whole verifikat left the ledger side and 13 000 showed as unexplained.
    await scene.head("M1", "2026-08-12", [-8000, -9000, -4000], source_type="import", series="M")
    await scene.row("r-fskatt", "2026-08-12", -8000, linked="M1")
    await scene.snapshot(-8000)
    s = await scene.status()
    assert (s["ledger_balance"], s["difference"], s["unexplained_difference"]) == (-21000, 13000, 0)
    assert (s["counts"]["matched"], s["counts"]["unmatched_ledger"]) == (1, 1)
    [voucher] = s["items"]["unmatched_ledger"]
    assert (scene.name(voucher["item_id"]), voucher["amount"]) == ("M1", -13000)
    assert voucher["partially_linked"] == {"entry_amount": -21000, "linked_amount": -8000, "linked_count": 1}
    assert s["is_reconciled"] is False

  async def test_a_net_zero_voucher_with_only_the_payment_linked_keeps_the_debit_as_a_remainder(self, scene: Scene) -> None:
    await scene.head("P1", "2026-08-10", [10000, -10000], series="P")
    await scene.row("r-pay", "2026-08-10", 10000, linked="P1")
    await scene.row("r-debit", "2026-08-12", -10000)
    await scene.snapshot(0)
    s = await scene.status()
    assert s["unexplained_difference"] == 0
    [voucher] = s["items"]["unmatched_ledger"]
    assert (scene.name(voucher["item_id"]), voucher["amount"]) == ("P1", -10000)
    assert voucher["partially_linked"] == {"entry_amount": 0, "linked_amount": 10000, "linked_count": 1}
    # The debit row is exactly what the voucher still holds: it is covered.
    assert (s["cover"]["kind"], s["cover"]["event_ids"]) == ("events_equal", [scene.ids["r-debit"]])

  async def test_a_link_to_a_posted_verifikat_without_any_1630_line_stays_an_integrity_finding(self, scene: Scene) -> None:
    await scene.head("X1", "2026-08-03", None, series="X")
    await scene.row("r1", "2026-08-03", 700, linked="X1")
    await scene.snapshot(700)
    s = await scene.status()
    assert (s["counts"]["matched"], s["counts"]["unmatched_ledger"]) == (1, 0)
    assert (s["unexplained_difference"], s["is_reconciled"]) == (700, False)

  async def test_a_verifikat_before_the_history_start_linked_for_part_of_its_amount_the_rest_stays_opening_balance(self, scene: Scene) -> None:
    # Booked 01-21 with 5 000 on 1630; Skatteverket's first row we hold is 2 075 the day after. The other 2 925 belongs
    # to rows before the history.
    await scene.head("A2", "2026-01-21", [5000])
    await scene.row("r-pay", "2026-01-22", 2075, linked="A2")
    await scene.snapshot(2075)
    s = await scene.status()
    sk = s["skattekonto"]
    assert (sk["history_start"], sk["ledger_balance_before_start"], sk["opening_difference"]) == ("2026-01-22", 2925, -2925)
    assert (s["counts"]["matched"], s["counts"]["unmatched_ledger"]) == (1, 0)
    assert s["unexplained_difference"] == 0


def dated(name: str, on: str, amount: str | int) -> DatedAmount:
  return DatedAmount(on, money(amount), name)


def cover_point(
  events: list[DatedAmount], entries: list[DatedAmount], *, ignored: list[DatedAmount] | None = None, opening: int | None = 0
) -> LedgerCoverPoint | None:
  return find_ledger_cover_point(
    open_events=events, open_entries=entries, ignored_events=ignored or [], opening_difference=None if opening is None else Decimal(opening)
  )


class TestFindLedgerCoverPoint:
  """Arithmetic only, exact to the öre."""

  MAY = (dated("e1", "2026-05-12", -8000), dated("e2", "2026-05-12", "-4500.5"), dated("e3", "2026-05-20", 12000))

  async def test_no_unlinked_verifikat_on_1630_or_no_open_row_never_a_cover(self) -> None:
    assert cover_point([dated("e1", "2026-05-12", -8000)], []) is None
    assert cover_point([], [dated("v1", "2026-05-31", -8000)]) is None

  async def test_events_equal_the_open_verifikat_sum_exactly_to_the_open_rows_up_to_a_verifikat_date(self) -> None:
    assert cover_point(list(self.MAY), [dated("v1", "2026-05-31", "-500.5")]) == LedgerCoverPoint("2026-05-31", "events_equal")

  async def test_one_ore_off_is_not_a_cover(self) -> None:
    assert cover_point(list(self.MAY), [dated("v1", "2026-05-31", "-500.49")]) is None

  async def test_ledger_agrees_open_verifikat_minus_open_rows_equals_the_opening_difference_plus_the_ignored_rows(self) -> None:
    events, entries = [dated("e1", "2026-06-12", -8000)], [dated("v1", "2026-12-31", -30000)]
    # -30 000 - (-8 000) = -22 000 = opening difference -21 900 + ignored -100
    assert cover_point(events, entries, ignored=[dated("", "2026-07-01", -100)], opening=-21900) == LedgerCoverPoint("2026-12-31", "ledger_agrees")
    # Without a known opening difference only events_equal can hold.
    assert cover_point(events, entries, opening=None) is None

  async def test_a_verifikat_waiting_for_skatteverket_next_to_an_unrelated_unbooked_row_is_no_cover(self) -> None:
    assert cover_point([dated("e-ranta", "2026-08-05", -12)], [dated("v-payment", "2026-08-18", 10000)]) is None

  async def test_rows_netting_to_zero_are_never_a_cover_and_the_latest_date_that_holds_wins(self) -> None:
    assert (
      cover_point([dated("e1", "2026-08-10", 10000), dated("e2", "2026-08-12", -10000)], [dated("v1", "2026-08-31", 300), dated("v2", "2026-08-31", -300)])
      is None
    )
    # Monthly summaries: each month closes; a July row is still unbooked and uncovered.
    assert cover_point(
      [dated("e-may", "2026-05-12", -8000), dated("e-jun", "2026-06-12", -9000), dated("e-jul", "2026-07-12", -9500)],
      [dated("v-may", "2026-05-31", -8000), dated("v-jun", "2026-06-30", -9000)],
    ) == LedgerCoverPoint("2026-06-30", "events_equal")


class TestMonthlySummariesFromThePreviousSystemBecomeProposals:
  """PH 171: the previous system booked each month's charges and interest as one verifikat on the draw day, and each
  payment in as its own. The payments are linked; the charges and the interest a week before have no verifikat of their
  own, so every one of them used to wait for a click."""

  JULY = (("jul-ranta", "2026-07-05", 91), ("jul-ag", "2026-07-14", -33682), ("jul-prel", "2026-07-14", -9884), ("jul-skatt", "2026-07-14", -25746))
  AUGUST = (
    ("aug-ranta", "2026-08-02", 74),
    ("aug-ag", "2026-08-18", -16841),
    ("aug-moms", "2026-08-18", -114824),
    ("aug-prel", "2026-08-18", -11393),
    ("aug-skatt", "2026-08-18", -12873),
  )

  async def months(self, scene: Scene, *, ignored: str | None = None, suggested: dict[str, str] | None = None) -> None:
    await scene.head("M7", "2026-07-14", [-69221], source_type="import", series="M", description="Skattekonto juli")
    await scene.head("A5", "2026-07-14", [69312], source_type="import")
    await scene.head("M8", "2026-08-18", [-155857], source_type="import", series="M", description="Skattekonto augusti")
    await scene.head("A29", "2026-08-18", [155931], source_type="import")
    for name, on, amount in (*self.JULY, *self.AUGUST):
      await scene.row(name, on, amount, is_ignored=name == ignored, suggested=(suggested or {}).get(name))
    await scene.row("jul-in", "2026-07-15", 69312, linked="A5")
    await scene.row("aug-in", "2026-08-19", 155931, linked="A29")
    await scene.snapshot(165)

  async def test_proposes_each_month_to_the_verifikat_that_holds_it_one_group_per_verifikat_and_moves_no_figure(self, scene: Scene) -> None:
    await self.months(scene)
    s = await scene.status()
    assert (s["difference"], s["unexplained_difference"]) == (0, 0)
    assert s["counts"] == {"proposed": 9, "unmatched_external": 0, "unmatched_ledger": 2, "matched": 2, "ignored": 0}
    assert s["items"]["unmatched_external"] == []

    proposed = s["items"]["proposed"]
    july = [i for i in proposed if scene.name(i["item_id"]).startswith("jul-")]
    assert len(july) == 4
    for item in july:
      p = item["proposal"]
      assert (scene.name(p["journal_entry_id"]), p["voucher_series"], p["voucher_number"], p["entry_status"]) == ("M7", "M", 7, "posted")
      assert [scene.name(i) for i in p["external_ids"]] == ["jul-ranta", "jul-ag", "jul-prel", "jul-skatt"]
      assert item["actions"] == ["match", "book", "ignore"]
    assert july[0]["proposal"]["reasons"] == ["summan av 4 händelser är exakt verifikatets belopp på 1630", "2026-07-05 till 2026-07-14"]
    august = [i for i in proposed if scene.name(i["item_id"]).startswith("aug-")]
    assert {scene.name(i["proposal"]["journal_entry_id"]) for i in august} == {"M8"}
    assert len(august[0]["proposal"]["external_ids"]) == 5
    # Date order in the bucket, as the page lists it.
    assert [i["date"] for i in proposed] == sorted(i["date"] for i in proposed)

    # The bridge counts both buckets on one line: unchanged by the move.
    external = next(b for b in s["bridge"] if b["key"] == "unmatched_external")
    assert (external["count"], external["amount"]) == (9, -sum(amount for _, _, amount in (*self.JULY, *self.AUGUST)))
    # The cover still says why the rows must not be booked.
    assert (s["cover"]["through_date"], s["cover"]["kind"], s["cover"]["event_count"]) == ("2026-08-18", "events_equal", 9)
    assert all(i["covered_by_ledger"] is True for i in proposed)

  async def test_leaves_a_month_whose_rows_do_not_add_up_to_its_verifikat_to_the_manual_match_and_proposes_the_month_after_it(self, scene: Scene) -> None:
    # July's preliminärskatt is ignored: M7 holds 9 884 more than July's open rows.
    await self.months(scene, ignored="jul-prel")
    s = await scene.status()
    assert (s["counts"]["proposed"], s["counts"]["unmatched_external"], s["counts"]["ignored"]) == (5, 3, 1)
    assert sorted(scene.names_of(s["items"]["proposed"])) == sorted(name for name, _, _ in self.AUGUST)
    assert sorted(scene.names_of(s["items"]["unmatched_external"])) == ["jul-ag", "jul-ranta", "jul-skatt"]

  async def test_leaves_a_standing_proposal_and_its_verifikat_alone(self, scene: Scene) -> None:
    # A persisted proposal names M8 for the moms row alone: the plan neither regroups it nor offers M8 to the rest.
    await self.months(scene, suggested={"aug-moms": "M8"})
    s = await scene.status()
    proposed = {scene.name(i["item_id"]): i["proposal"] for i in s["items"]["proposed"]}
    assert scene.name(proposed["aug-moms"]["journal_entry_id"]) == "M8"
    assert "external_ids" not in proposed["aug-moms"]
    assert len([p for p in proposed.values() if scene.name(p["journal_entry_id"]) == "M7"]) == 4
    assert sorted(scene.names_of(s["items"]["unmatched_external"])) == ["aug-ag", "aug-prel", "aug-ranta", "aug-skatt"]

  async def test_counts_the_planned_rows_outside_the_window_too(self, scene: Scene) -> None:
    await self.months(scene)
    s = await scene.status(window_from="2026-08-01", window_to="2026-08-31")
    assert (s["counts"]["proposed"], s["counts"]["unmatched_external"]) == (9, 0)
    assert all(name.startswith("aug-") for name in scene.names_of(s["items"]["proposed"]))

  async def test_keeps_the_plan_and_the_open_ledger_beside_the_status(self, scene: Scene) -> None:
    """Not a TS case of this file: skattekontoPlannedHolds and skattekontoOpenLedger, complete and unwindowed, which the
    booking guard and the 1:N link read."""
    await self.months(scene)
    result = await get_skattekonto_reconciliation_status(scene.session, scene.s.company_id, today=TODAY, window_from="2026-08-01")
    assert result is not None
    assert {scene.name(k): v["amount"] for k, v in result.open_ledger.items()} == {"M7": -69221, "M8": -155857}
    hold = result.planned_holds[scene.ids["jul-ag"]]
    assert (scene.name(hold["entry"]["journal_entry_id"]), hold["entry"]["open_amount"], hold["total"]) == ("M7", -69221, -69221)
    assert (len(hold["event_ids"]), hold["from_date"], hold["to_date"]) == (4, "2026-07-05", "2026-07-14")
    assert "open_ledger" not in result.as_dict()
    assert "planned_holds" not in result.as_dict()


class TestOneEventOverTwoVerifikat:
  """crm#1183: a +29 event booked as +37 and corrected by -8 the same day."""

  async def books(self, scene: Scene, *, linked: str | None = None) -> None:
    await scene.head("A77", "2026-08-01", [37], source_type="import")
    await scene.head("A76", "2026-08-01", [-8], source_type="import")
    await scene.row("r29", "2026-08-01", 29, linked=linked)
    await scene.snapshot(29)

  async def test_unlinked_one_open_event_two_open_verifikat_explained_but_not_reconciled(self, scene: Scene) -> None:
    await self.books(scene)
    s = await scene.status()
    assert (s["unexplained_difference"], s["is_reconciled"]) == (0, False)
    assert (s["counts"]["unmatched_external"], s["counts"]["unmatched_ledger"]) == (1, 2)
    assert s["skattekonto"]["covered"]["kind"] == "events_equal"

  async def test_split_the_row_on_its_primary_plus_a_live_settlement_of_the_remainder_nothing_open_reconciled(self, scene: Scene) -> None:
    await self.books(scene, linked="A77")
    settlement_id = await scene.settle(("A77", 8), ("A76", -8))

    s = await scene.status()
    assert s["unexplained_difference"] == 0
    assert s["counts"] == {"proposed": 0, "unmatched_external": 0, "unmatched_ledger": 0, "matched": 1, "ignored": 0}
    assert s["is_reconciled"] is True
    line = next(b for b in s["bridge"] if b["key"] == "unmatched_ledger")
    assert (line["amount"], line["count"]) == (0, 0)
    assert s["skattekonto"]["covered"] is None
    settled = {scene.name(i["item_id"]): i for i in s["items"]["matched"] if i["side"] == "ledger"}
    assert {name: i["amount"] for name, i in settled.items()} == {"A76": -8, "A77": 8}
    a76 = settled["A76"]
    assert (a76["settlement"]["settlement_id"], a76["settlement"]["state"], a76["actions"]) == (settlement_id, "settled", ["unmatch"])
    [other] = a76["settlement"]["counterparts"]
    assert (scene.name(other["journal_entry_id"]), other["amount"], other["voucher_number"]) == ("A77", 8, 77)
    row = next(i for i in s["items"]["matched"] if i["side"] == "external")
    assert (scene.name(row["item_id"]), scene.name(row["linked_journal_entry_id"])) == ("r29", "A77")

  async def test_a_settlement_that_no_longer_sums_to_zero_is_ignored_the_verifikat_stay_open_flagged_broken(self, scene: Scene) -> None:
    # The row was unlinked by a path that left the settlement live.
    await self.books(scene)
    await scene.settle(("A77", 8), ("A76", -8))
    s = await scene.status()
    assert (s["unexplained_difference"], s["is_reconciled"]) == (0, False)
    assert (s["counts"]["unmatched_external"], s["counts"]["unmatched_ledger"]) == (1, 2)
    assert [i["settlement"]["state"] for i in s["items"]["unmatched_ledger"]] == ["broken", "broken"]
    assert "unmatch" in s["items"]["unmatched_ledger"][0]["actions"]


class TestOn2012:
  """PH 175: an enskild firma that runs its skattekonto on 2012 in eget kapital is reconciled on 2012, never on 1630."""

  async def test_reads_every_ledger_figure_on_the_company_account_and_says_so(self, scene: Scene) -> None:
    await scene.session.execute(
      text("""
        INSERT INTO company_settings (company_id, user_id, entity_type, skattekonto_account) VALUES (:c, :u, 'enskild_firma', '2012')
        ON CONFLICT (company_id) DO UPDATE SET entity_type = 'enskild_firma', skattekonto_account = '2012'
      """),
      {"c": scene.s.company_id, "u": scene.s.user_id},
    )
    await scene.head("A5", "2026-07-12", [3000], account="2012")
    await scene.head("A6", "2026-07-12", [777])  # on 1630: no part of this skattekonto
    await scene.row("r-in", "2026-07-12", 3000)
    await scene.row("r-f", "2026-07-12", -2500)
    await scene.snapshot(500)

    s = await scene.status()
    assert s["account_number"] == "2012"
    assert (s["ledger_balance"], scene.names_of(s["items"]["unmatched_ledger"])) == (3000, ["A5"])
    assert {c[0][2] for c in scene.sums.calls} == {"2012"}
    assert [c[0][1:] for c in scene.floor.calls] == [(scene.s.company_id, "2012", TODAY)]
    labels = {b["key"]: b["label_sv"] for b in s["bridge"]}
    assert labels["ledger_balance"] == "Bokfört på 2012"
    assert labels["unmatched_ledger"] == "Rader på 2012 utan händelse hos Skatteverket"

  async def test_takes_the_account_the_caller_already_resolved_without_reading_it_again(self, scene: Scene, monkeypatch: pytest.MonkeyPatch) -> None:
    resolve = Recorder("1630")
    monkeypatch.setattr(skatteverket, "resolve_skattekonto_account", resolve)
    await scene.row("r-1", "2026-07-12", 100)
    await scene.snapshot(0)
    assert (await scene.status(account="2012"))["account_number"] == "2012"
    assert resolve.calls == []
