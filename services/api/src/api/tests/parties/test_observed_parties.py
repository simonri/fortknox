"""Ports of the observed-parties tests, ported early by parties.api.01:

- src/lib/parties/__tests__/observed.test.ts (11 cases: 3 + the 7 rhythmFromCadence rows). The TS mocked
  supabase.rpc; here the RPC (api.parties.observed.get_observed_parties_rpc) is replaced the same way.
- tests/pg/observed-parties-rpc.pg.test.ts (16 cases; 15 ported, 1 dropped), against the Python RPC on real Postgres.

The ledger_key parity cases ran the shared fixtures through SQL public.ledger_key() and the TS. Fortknox keys the RPC
with the Python port of the TS (there is no SQL copy), so they pin that the key the RPC groups on is the shared
fixtures' expected key, NULL included. "Preserves complete results across … limits" compared the optimised RPC with
the migration's original query text; the original needs SQL ledger_key, so the case pins the same inputs by their
documented outcome instead: the clamped limit (NULL is 200, below 1 is none, above 1000 is 1000) cuts the one complete
ranking, the window drops earlier vouchers, and the synthetic/boundary rows carry the expected numbers.

The cases that compared the function with the one it replaced (20261123005000, 20261126011500) are pinned the same way:
every answer is the complete ranking cut to the top `limit`, plus the named keys, in the ranking's order. The plan cases
read the plans of both statements the Python RPC runs (the descriptions, then the figures) through auto_explain; the
"with the row-level policies" half has no counterpart (no RLS).

Dropped: "retains invoker security and the authenticated/service grants" asserted pg_proc grants; the RPC is a Python
service and there are no Postgres roles or grants (PLAN 4.1 step 4).
"""

import json
from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.parties import observed as observed_module
from api.parties.ledger_key import ledger_key
from api.parties.observed import OBSERVED_PARTIES_MAX, get_observed_parties, get_observed_parties_rpc, rhythm_from_cadence
from api.parties.rpc import RpcError
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_fiscal_period, insert_posted_journal_entry, insert_transaction, seed_company
from api.tests.parties.test_ledger_key_and_names import LEDGER_KEY_CASES
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def obs_row(**over: Any) -> dict[str, Any]:
  return {
    "key": "beijer byggmaterial",
    "name": "Levfakt Beijer Byggmaterial AB (2089)",
    "variants": ["Levfakt Beijer Byggmaterial AB (2089)"],
    "variant_count": 1,
    "occurrences": 12,
    "expense_sek": 48000,
    "revenue_sek": 0,
    "first_seen": "2026-01-05",
    "last_seen": "2026-06-09",
    "cadence_days": 14,
    "dominant_account_number": "4000",
    "dominant_account_share": 0.9,
    "dominant_account_count": 11,
    "dominant_account_total": 12,
    **over,
  }


class TestGetObservedParties:
  async def test_calls_the_rpc_with_company_window_and_limit_and_classifies_each_row(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
    calls: list[tuple[Any, ...]] = []

    async def rpc(_s: Any, company_id: Any, from_date: Any, limit: Any, _keys: Any) -> Any:
      calls.append((company_id, from_date, limit))
      return [obs_row(), obs_row(key="inköp av varor", name="Inköp av varor", dominant_account_number="4010")]

    monkeypatch.setattr(observed_module, "get_observed_parties_rpc", rpc)
    out = await get_observed_parties(session, "co-1", from_date="2025-09-01", limit=50)
    assert calls == [("co-1", "2025-09-01", 50)]
    assert [(p["key"], p["label"], p["rhythm"]) for p in out] == [("beijer byggmaterial", "party", "irregular"), ("inköp av varor", "category", "irregular")]

  async def test_asks_for_no_more_than_the_rpc_ranks_and_names_keys_only_when_given(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
    calls: list[tuple[Any, ...]] = []

    async def rpc(_s: Any, *args: Any) -> Any:
      calls.append(args)
      return []

    monkeypatch.setattr(observed_module, "get_observed_parties_rpc", rpc)
    await get_observed_parties(session, "co-1", limit=5000)
    await get_observed_parties(session, "co-1", limit=1, keys=["loopia", "kund ab", "loopia"])
    await get_observed_parties(session, "co-1", keys=[])
    assert calls == [("co-1", None, OBSERVED_PARTIES_MAX, None), ("co-1", None, 1, ["loopia", "kund ab"]), ("co-1", None, 200, None)]

  async def test_filters_to_the_requested_labels(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
    async def rpc(*_args: Any) -> Any:
      return [obs_row(), obs_row(key="löneutbetalning anställd 3", name="Löneutbetalning", dominant_account_number="7210")]

    monkeypatch.setattr(observed_module, "get_observed_parties_rpc", rpc)
    out = await get_observed_parties(session, "co-1", labels=["party"])
    assert [p["key"] for p in out] == ["beijer byggmaterial"]

  async def test_surfaces_rpc_errors_and_tolerates_a_null_payload(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> None:
    async def failing(*_args: Any) -> Any:
      raise RpcError("boom")

    monkeypatch.setattr(observed_module, "get_observed_parties_rpc", failing)
    with pytest.raises(RuntimeError, match="get_observed_parties failed: boom"):
      await get_observed_parties(session, "co-1")

    async def empty(*_args: Any) -> Any:
      return None

    monkeypatch.setattr(observed_module, "get_observed_parties_rpc", empty)
    assert await get_observed_parties(session, "co-1") == []


@pytest.mark.parametrize(
  ("days", "expected"),
  [(None, None), (7, "weekly"), (30, "monthly"), (91, "quarterly"), (365, "yearly"), (2, "irregular"), (180, "irregular")],
)
async def test_rhythm_from_cadence(days: int | None, expected: str | None) -> None:
  assert rhythm_from_cadence(days) == expected


class TestLedgerKeyParity:
  async def test_mirrors_lib_parties_ledger_key_ts_on_the_shared_fixtures(self) -> None:
    for raw, expected in LEDGER_KEY_CASES:
      assert ledger_key(raw) == expected, raw

  async def test_treats_null_as_an_empty_key(self) -> None:
    assert ledger_key(None) == ""


def expense(account: str, amount: Any) -> list[Line]:
  return [Line(account, debit_amount=Decimal(str(amount))), Line("2440", credit_amount=Decimal(str(amount)))]


def revenue(amount: int, account: str = "3011") -> list[Line]:
  net = Decimal(amount)
  return [Line("1510", debit_amount=net * Decimal("1.25")), Line(account, credit_amount=net), Line("2611", credit_amount=net * Decimal("0.25"))]


BEIJER = ledger_key("Levfakt Beijer Byggmaterial AB (2089)")
ACME = ledger_key("Kundfaktura Acme Konsult AB")
LOOPIA = ledger_key("Loopia AB")
TELIA = ledger_key("Telia Sverige AB")


class _Voucher:
  """insertPostedJournalEntry with the next A-series number."""

  def __init__(self, session: AsyncSession, seeded: Seeded) -> None:
    self.session, self.seeded, self.n = session, seeded, 0

  async def __call__(
    self, description: str, lines: list[Line], *, entry_date: date = date(2026, 6, 1), source_type: str = "import", fiscal_period_id: UUID | None = None
  ) -> UUID:
    self.n += 1
    return await insert_posted_journal_entry(
      self.session,
      self.seeded,
      voucher_number=self.n,
      description=description,
      lines=lines,
      entry_date=entry_date,
      source_type=source_type,
      fiscal_period_id=fiscal_period_id,
    )


async def observed(session: AsyncSession, s: Seeded, from_date: str | None = None) -> list[dict[str, Any]]:
  async with as_user(session, s.user_id, s.company_id):
    return await get_observed_parties_rpc(session, s.company_id, from_date, 200)


def _clamp(limit: int | None) -> int:
  return max(0, min(200 if limit is None else limit, 1000))


class TestGetObservedPartiesPg:
  async def test_preserves_complete_results_across_variants_same_day_recurrence_account_ties_rounding_and_limits(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    voucher = _Voucher(session, s)
    for i in range(12):
      await voucher(
        f"Levfakt Synthetic Services AB ({10000 + i})",
        [
          Line("4000", debit_amount=Decimal("0.49")),
          Line("4010", debit_amount=Decimal("0.49")),
          Line("8310", credit_amount=Decimal("0.01")),
          Line("2440", credit_amount=Decimal("0.97")),
        ],
        entry_date=date(2026, 1, 1 + (i // 2) * 2),
      )
    for description in ("Levfakt Alpha AB", "Levfakt Alpha AB", "Levfakt Beta AB", "Levfakt Beta AB"):
      await voucher(description, expense("6542", "12.25"), entry_date=date(2026, 2, 1))
    await voucher("   ", expense("4000", 500))
    await voucher("1234567890", expense("4000", 500))
    await voucher("Excluded VAT", expense("4000", 500), source_type="vat_settlement")
    await voucher("Excluded balance", expense("1930", 500))
    await voucher(
      "Result boundaries",
      [
        Line("3000", credit_amount=1),
        Line("3999", credit_amount=1),
        Line("4000", debit_amount=2),
        Line("7999", debit_amount=2),
        Line("8000", credit_amount=1),
        Line("8999", credit_amount=1),
      ],
    )

    async with as_user(session, s.user_id, s.company_id):
      for from_date in (None, "2026-01-05", "2027-01-01"):
        complete = await get_observed_parties_rpc(session, s.company_id, from_date, 1000)
        for limit in (None, -1, 0, 1, 2, 200, 1000, 5000):
          assert await get_observed_parties_rpc(session, s.company_id, from_date, limit) == complete[: _clamp(limit)], f"{from_date}/{limit}"
      windowed = await get_observed_parties_rpc(session, s.company_id, "2026-01-05", 200)
      assert next(r for r in windowed if r["key"] == "synthetic services")["occurrences"] == 8
      assert await get_observed_parties_rpc(session, s.company_id, "2027-01-01", 200) == []
      rows = await get_observed_parties_rpc(session, s.company_id, None, 200)
    keys = [r["key"] for r in rows]
    assert "excluded vat" not in keys and "excluded balance" not in keys and "" not in keys
    synthetic = next(r for r in rows if r["key"] == "synthetic services")
    assert {k: synthetic[k] for k in ("occurrences", "variant_count", "cadence_days", "expense_sek", "dominant_account_number")} == {
      "occurrences": 12,
      "variant_count": 12,
      "cadence_days": 2,
      "expense_sek": 12,
      "dominant_account_number": "4000",
    }
    assert (synthetic["dominant_account_count"], synthetic["dominant_account_total"], synthetic["dominant_account_share"]) == (12, 36, 0.34)
    assert len(synthetic["variants"]) == 8
    boundaries = next(r for r in rows if r["key"] == "result boundaries")
    assert {k: boundaries[k] for k in ("expense_sek", "revenue_sek", "dominant_account_number", "dominant_account_count", "dominant_account_total")} == {
      "expense_sek": 4,
      "revenue_sek": 2,
      "dominant_account_number": "3000",
      "dominant_account_count": 1,
      "dominant_account_total": 6,
    }
    assert boundaries["dominant_account_share"] == 0.25

  async def test_returns_every_named_key_whatever_its_rank_with_the_stats_the_ranking_gives_it(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    voucher = _Voucher(session, s)
    await voucher("Levfakt Beijer Byggmaterial AB (2089)", expense("4000", 1000), entry_date=date(2026, 1, 10))
    await voucher("Telia Sverige AB", expense("6212", 500), entry_date=date(2026, 2, 10))
    previous = await insert_fiscal_period(session, s.user_id, s.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
    await voucher("Kundfaktura Acme Konsult AB", revenue(100), entry_date=date(2025, 3, 1), fiscal_period_id=previous)
    await voucher("Kundfaktura Acme Konsult AB", revenue(100), entry_date=date(2026, 3, 1))

    async with as_user(session, s.user_id, s.company_id):
      complete = await get_observed_parties_rpc(session, s.company_id, None, 200)
      assert [r["key"] for r in complete] == [BEIJER, TELIA, ACME]

      # Ranked to one key, then the smallest named: both, once each, by money.
      named = await get_observed_parties_rpc(session, s.company_id, None, 1, [ACME, BEIJER, "no such key"])
      assert named == [complete[0], complete[2]]
      assert {k: named[1][k] for k in ("occurrences", "revenue_sek", "dominant_account_number", "cadence_days")} == {
        "occurrences": 2,
        "revenue_sek": 200,
        "dominant_account_number": "3011",
        "cadence_days": 365,
      }

      # None and an empty list leave the ranked answer as it was.
      assert (
        await get_observed_parties_rpc(session, s.company_id, None, 1) == await get_observed_parties_rpc(session, s.company_id, None, 1, []) == complete[:1]
      )

      # The window still applies to a named key.
      windowed = await get_observed_parties_rpc(session, s.company_id, "2026-01-01", 1, [ACME])
      acme = next(r for r in windowed if r["key"] == ACME)
      assert (acme["occurrences"], acme["revenue_sek"]) == (1, 100)

  async def test_groups_posted_vouchers_by_ledger_key_sums_expense_sek_and_reports_cadence_and_dominant_account(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    voucher = _Voucher(session, s)
    await voucher("Levfakt BEIJER BYGGMATERIAL AB (2089)", expense("4000", 1000), entry_date=date(2026, 1, 10))
    await voucher("Levfakt Beijer Byggmaterial AB, 097 (1001)", expense("4000", 2000), entry_date=date(2026, 2, 9))
    await voucher("Levfakt Beijer Byggmaterial AB (2089)", expense("4010", 500), entry_date=date(2026, 3, 11))
    await voucher("Inköp av varor", expense("4010", 300), entry_date=date(2026, 3, 15))

    rows = await observed(session, s)
    beijer = next(r for r in rows if r["key"] == "beijer byggmaterial")
    assert (beijer["occurrences"], beijer["variant_count"], beijer["expense_sek"], beijer["revenue_sek"]) == (3, 3, 3500, 0)
    assert beijer["cadence_days"] == 30
    assert beijer["dominant_account_number"] == "4000"
    # Laplace: (2+1)/(3+2)
    assert beijer["dominant_account_share"] == 0.6
    assert any(r["key"] == "inköp av varor" for r in rows)
    # Sorted by money, so Beijer comes first.
    assert rows[0]["key"] == "beijer byggmaterial"

  async def test_counts_revenue_on_3xxx_credits_and_skips_pure_balance_sheet_vouchers(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    voucher = _Voucher(session, s)
    await voucher(
      "Kundfaktura Acme Konsult AB",
      [Line("1510", debit_amount=12500), Line("3011", credit_amount=10000), Line("2611", credit_amount=2500)],
      entry_date=date(2026, 4, 1),
    )
    await voucher("Överföring till sparkonto", [Line("1940", debit_amount=5000), Line("1930", credit_amount=5000)], entry_date=date(2026, 4, 2))
    rows = await observed(session, s)
    assert [r["key"] for r in rows] == ["kundfaktura acme konsult"]
    assert rows[0]["revenue_sek"] == 10000

  async def test_excludes_storno_opening_balance_year_end_and_vat_settlement_vouchers_and_honours_the_window(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    previous = await session.scalar(
      text("""
        INSERT INTO fiscal_periods (user_id, company_id, name, period_start, period_end) VALUES (:u, :c, 'FY 2025', '2025-01-01', '2025-12-31')
        RETURNING id
      """),
      {"u": s.user_id, "c": s.company_id},
    )
    await insert_posted_journal_entry(
      session,
      Seeded(s.user_id, s.company_id, previous),
      voucher_number=1,
      description="Telia Sverige AB",
      lines=expense("6212", 100),
      entry_date=date(2025, 6, 1),
      source_type="import",
    )
    voucher = _Voucher(session, s)
    await voucher("Telia Sverige AB", expense("6212", 100), entry_date=date(2026, 6, 1))
    await voucher("Telia Sverige AB", expense("6212", 100), entry_date=date(2026, 6, 2), source_type="storno")
    await voucher("Ingående balans", expense("4000", 100), entry_date=date(2026, 1, 1), source_type="opening_balance")
    await voucher("Årets resultat", expense("8999", 100), entry_date=date(2026, 12, 31), source_type="year_end")

    every = await observed(session, s)
    assert next(r for r in every if r["key"] == "telia sverige")["occurrences"] == 2
    assert not any(r["key"] in ("ingående balans", "årets resultat") for r in every)
    windowed = await observed(session, s, "2026-01-01")
    assert next(r for r in windowed if r["key"] == "telia sverige")["occurrences"] == 1

  async def test_leaves_vouchers_that_carry_a_bank_merchant_name_to_the_bank_keyed_rpc(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    voucher = _Voucher(session, s)
    with_bank = await voucher("Loopia AB", [Line("6542", debit_amount=99), Line("1930", credit_amount=99)], entry_date=date(2026, 5, 1))
    await voucher("Loopia AB", expense("6542", 99), entry_date=date(2026, 5, 2))
    tx = await insert_transaction(
      session, s.company_id, s.user_id, journal_entry_id=with_bank, description="LOOPIA AB", amount=-99, transaction_date=date(2026, 5, 1)
    )
    await session.execute(text("UPDATE transactions SET merchant_name = 'LOOPIA AB' WHERE id = :id"), {"id": tx})
    loopia = next(r for r in await observed(session, s) if r["key"] == "loopia")
    assert loopia["occurrences"] == 1

  async def test_does_not_leak_across_companies_and_returns_empty_for_an_empty_company(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    await _Voucher(session, a)("Levfakt Exempelbageriet AB (167)", expense("4000", 100))
    assert await observed(session, b) == []
    # A member of company b asking for company a's rows sees nothing (Accounted's RLS).
    async with as_user(session, b.user_id, b.company_id):
      assert await get_observed_parties_rpc(session, a.company_id, None, 200) == []


type PlanNode = dict[str, Any]


async def rpc_plans(session: AsyncSession, company_id: UUID, limit: int, keys: list[str] | None) -> list[PlanNode]:
  """The plans, with row counts, of the statements that read voucher lines: auto_explain reports each to the client."""
  driver = (await (await session.connection()).get_raw_connection()).driver_connection
  assert driver is not None
  notices: list[str] = []

  def on_notice(_conn: Any, message: Any) -> None:
    if message.message:
      notices.append(message.message)

  driver.add_log_listener(on_notice)
  savepoint = await session.begin_nested()
  try:
    await session.execute(text("LOAD 'auto_explain'"))
    for setting in ("log_min_duration = 0", "log_analyze = on", "log_format = json", "log_level = notice"):
      await session.execute(text(f"SET LOCAL auto_explain.{setting}"))
    await get_observed_parties_rpc(session, company_id, None, limit, keys)
  finally:
    await savepoint.rollback()
    driver.remove_log_listener(on_notice)
  plans = [json.loads(m[m.index("{") :])["Plan"] for m in notices if '"Plan"' in m and "journal_entry_lines" in m]
  assert len(plans) == 2
  return plans


def loops(node: PlanNode, relation: str) -> list[int]:
  own = [int(node.get("Actual Loops", 0))] if node.get("Relation Name") == relation else []
  return own + [n for child in node.get("Plans", []) for n in loops(child, relation)]


def cte_rereads(node: PlanNode) -> list[str]:
  """Plan nodes that ran more than once over a CTE: a CTE read again for each row of another."""

  def reads_cte(n: PlanNode) -> bool:
    return n["Node Type"] == "CTE Scan" or any(reads_cte(c) for c in n.get("Plans", []))

  own = [f"{node['Node Type']} {node.get('CTE Name', '')} x{node['Actual Loops']}"] if node.get("Actual Loops", 0) > 1 and reads_cte(node) else []
  return own + [r for child in node.get("Plans", []) for r in cte_rereads(child)]


async def assert_answers_are_the_complete_ranking_cut(
  session: AsyncSession, s: Seeded, windows: list[str | None], limits: list[int | None], key_sets: list[list[str] | None]
) -> None:
  async with as_user(session, s.user_id, s.company_id):
    for from_date in windows:
      complete = await get_observed_parties_rpc(session, s.company_id, from_date, 1000)
      for limit in limits:
        for keys in key_sets:
          expected = [r for i, r in enumerate(complete) if i < _clamp(limit) or r["key"] in (keys or [])]
          assert await get_observed_parties_rpc(session, s.company_id, from_date, limit, keys) == expected, f"{from_date}/{limit}/{keys}"


async def bank_owned_voucher(session: AsyncSession, s: Seeded, voucher: _Voucher) -> None:
  """A voucher the bank side owns: a merchant name on its transaction."""
  with_bank = await voucher("Loopia AB", [Line("6542", debit_amount=99), Line("1930", credit_amount=99)], entry_date=date(2026, 5, 1))
  tx = await insert_transaction(
    session, s.company_id, s.user_id, journal_entry_id=with_bank, description="LOOPIA AB", amount=-99, transaction_date=date(2026, 5, 1)
  )
  await session.execute(text("UPDATE transactions SET merchant_name = 'LOOPIA AB' WHERE id = :id"), {"id": tx})


async def test_reads_each_voucher_s_lines_with_a_per_voucher_lateral_aggregate_never_a_join_the_planner_can_hash() -> None:
  # The join + GROUP BY let the planner scan every tenant's 3000-8999 lines once a company had about ten thousand
  # vouchers in the window. An aggregate subquery cannot be flattened, so the probe per voucher is the only plan.
  for statement in (observed_module._DESCRIPTIONS, observed_module._OBSERVED):
    money = statement.split("money AS MATERIALIZED")[1].split(
      "description FROM money" if statement is observed_module._DESCRIPTIONS else "descriptions AS MATERIALIZED"
    )[0]
    assert "CROSS JOIN LATERAL (" in money
    assert "WHERE l.journal_entry_id = e.id" in money
    assert "GROUP BY" not in money


class TestRankingNothing:
  """20261123005000: the dossier asks for its party's keys and no ranked key, and only the vouchers whose description
  keys to a named key are read."""

  # The vouchers whose description keys to Telia that may be read: posted, not storno, with money.
  telia_vouchers = 3

  @pytest_asyncio.fixture
  async def seeded(self, session: AsyncSession) -> Seeded:
    s = await seed_company(session)
    voucher = _Voucher(session, s)
    previous = await insert_fiscal_period(session, s.user_id, s.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
    # A key with many vouchers and variants, the top of the ranking.
    for i in range(9):
      lines = expense("4000" if i % 2 else "4010", 1000 + i)
      await voucher(f"Levfakt Beijer Byggmaterial AB ({2080 + i})", lines, entry_date=date(2026, 1 + i % 6, 10 + i % 3))
    # A customer over two years.
    await voucher("Kundfaktura Acme Konsult AB", revenue(100), entry_date=date(2025, 3, 1), fiscal_period_id=previous)
    await voucher("Kundfaktura Acme Konsult AB", revenue(100), entry_date=date(2026, 3, 1))
    # A small supplier, ranked last: what a dossier usually asks about.
    await voucher("Telia Sverige AB", expense("6212", 50), entry_date=date(2025, 6, 1), fiscal_period_id=previous)
    await voucher("Telia Sverige AB", expense("6212", 50), entry_date=date(2026, 2, 10))
    await voucher("TELIA SVERIGE AB", expense("6212", 50), entry_date=date(2026, 4, 10))
    # Telia vouchers to leave out whatever is asked: a storno, a balance-only voucher.
    await voucher("Telia Sverige AB", expense("6212", 50), entry_date=date(2026, 4, 11), source_type="storno")
    await voucher("Telia Sverige AB", expense("1930", 50), entry_date=date(2026, 4, 12))
    await bank_owned_voucher(session, s, voucher)
    await voucher("Loopia AB", expense("6542", 99), entry_date=date(2026, 5, 2))
    # Others, and descriptions that key to nothing.
    await voucher("Inköp av varor", expense("4010", 300), entry_date=date(2026, 3, 15))
    await voucher("1234567890", expense("4000", 10), entry_date=date(2026, 3, 16))
    await voucher("   ", expense("4000", 10), entry_date=date(2026, 3, 17))
    return s

  async def test_gives_the_dossier_its_party_s_stats_as_before_in_every_window(self, session: AsyncSession, seeded: Seeded) -> None:
    await assert_answers_are_the_complete_ranking_cut(
      session,
      seeded,
      windows=[None, "2026-01-01", "2026-04-01", "2027-01-01"],
      limits=[0, 1, 2, 1000],
      key_sets=[[TELIA], [BEIJER], [ACME, "no such key"], [LOOPIA], [TELIA, BEIJER, ACME, LOOPIA], [""], [], None],
    )
    # The seed reaches the cases: a named key has rows, the bank-owned voucher stays out.
    [telia] = await get_observed_parties_rpc(session, seeded.company_id, None, 0, [TELIA])
    assert (telia["key"], telia["occurrences"], telia["variant_count"]) == (TELIA, self.telia_vouchers, 2)
    [loopia] = await get_observed_parties_rpc(session, seeded.company_id, None, 0, [LOOPIA])
    assert (loopia["key"], loopia["occurrences"]) == (LOOPIA, 1)

  async def test_reads_only_the_named_key_s_vouchers_when_it_ranks_nothing(self, session: AsyncSession, seeded: Seeded) -> None:
    for plan in await rpc_plans(session, seeded.company_id, 0, [TELIA]):
      # Once per Telia voucher that passes the cheap filters (the balance-only one included: its money is read to find
      # there is none), never per voucher of the company.
      assert loops(plan, "journal_entry_lines") == [self.telia_vouchers + 1]
      assert loops(plan, "transactions") == [self.telia_vouchers + 1]

  async def test_reads_every_voucher_when_it_ranks_and_never_works_out_the_named_descriptions(self, session: AsyncSession, seeded: Seeded) -> None:
    for plan in await rpc_plans(session, seeded.company_id, 1000, [TELIA]):
      assert loops(plan, "journal_entry_lines")[0] > self.telia_vouchers + 1
      assert len([n for n in loops(plan, "journal_entries") if n > 0]) == 1


class TestReadsNoCteAgainPerRow:
  """20261126011500: planned with nested loops off, no CTE is read again for each row of another."""

  @pytest_asyncio.fixture
  async def seeded(self, session: AsyncSession) -> Seeded:
    s = await seed_company(session)
    voucher = _Voucher(session, s)
    previous = await insert_fiscal_period(session, s.user_id, s.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))

    async def post(entry_date: date, description: str, lines: list[Line], source_type: str = "import") -> None:
      period = previous if entry_date.year == 2025 else None
      await voucher(description, lines, entry_date=entry_date, source_type=source_type, fiscal_period_id=period)

    def day(offset: int) -> date:
      return date(2025, 1, 1) + timedelta(days=offset % 700)

    # 64 names without digits: ledger_key drops digit runs, so numbered names would share one key.
    syllables = ("ka", "lo", "mi", "ne", "ro", "su", "ta", "vi")

    def name(i: int) -> str:
      return f"{syllables[i % 8].capitalize()}{syllables[i // 8 % 8]}ra"

    accounts = ("4010", "5410", "6212", "6540", "5611")
    # Suppliers over two years: two to seven vouchers each, weekly, monthly, quarterly or irregular, every third voucher
    # on two result accounts.
    for i in range(48):
      step = (7, 30, 91, 13)[i % 4]
      for n in range(2 + i % 6):
        amount = Decimal(100 + 37 * i + 11 * n) + Decimal("0.25")
        account = accounts[(i + n) % len(accounts)]
        lines = (
          [Line(account, debit_amount=amount), Line("6570", debit_amount=10), Line("2440", credit_amount=amount + 10)]
          if n % 3 == 2
          else expense(account, amount)
        )
        await post(day(i * 5 + n * step), f"Levfakt {name(i)} Handel AB ({4000 + n})", lines)
    # Two suppliers with the same money and count: the name breaks the tie.
    for twin in ("Tvilling Beta AB", "Tvilling Alfa AB"):
      for on in (date(2025, 3, 3), date(2026, 3, 3)):
        await post(on, twin, expense("6230", 450))
    # Customers, on two revenue accounts.
    for i in range(12):
      for n in range(1 + i % 4):
        await post(day(40 + 9 * i + 30 * n), f"Kundfaktura {name(48 + i)} Konsult AB", revenue(1000 + 250 * i + 10 * n, "3041" if i % 2 else "3011"))
    # What is left out.
    await post(date(2026, 5, 5), f"Levfakt {name(0)} Handel AB (4999)", expense("4010", 99), "storno")
    await post(date(2026, 12, 31), "Årets resultat", expense("8999", 100), "year_end")
    await post(date(2026, 6, 30), "Momsredovisning", expense("4000", 100), "vat_settlement")
    await post(date(2026, 4, 2), "Överföring till sparkonto", expense("1940", 500))
    await post(date(2026, 4, 3), "   ", expense("4000", 500))
    await post(date(2026, 4, 4), "1234567890", expense("4000", 500))
    await bank_owned_voucher(session, s, voucher)
    return s

  async def test_answers_as_the_function_it_replaces_did_ranked_named_and_windowed(self, session: AsyncSession, seeded: Seeded) -> None:
    ranked = [r["key"] for r in await get_observed_parties_rpc(session, seeded.company_id, None, 1000)]
    # The seed reaches the cases: every supplier and customer and both twins are keys, the twins by name.
    assert len(ranked) == 48 + 12 + 2
    assert [k for k in ranked if k.startswith("tvilling")] == ["tvilling alfa", "tvilling beta"]
    await assert_answers_are_the_complete_ranking_cut(
      session,
      seeded,
      windows=[None, "2025-07-01", "2026-06-01", "2027-01-01"],
      limits=[None, 0, 1, 7, 1000],
      key_sets=[None, [], ranked[-3:], [ranked[0], "no such key"], [""]],
    )

  async def test_reads_no_cte_again_per_row_ranking_every_key_a_few_with_keys_named_or_only_named_keys(self, session: AsyncSession, seeded: Seeded) -> None:
    low = [r["key"] for r in await get_observed_parties_rpc(session, seeded.company_id, None, 1000)][-3:]
    for limit, keys in ((1000, None), (7, low), (0, low)):
      for plan in await rpc_plans(session, seeded.company_id, limit, keys):
        assert cte_rereads(plan) == [], f"{limit}/{keys}"
        # The vouchers are still probed one by one: the lines once per voucher read.
        assert loops(plan, "journal_entry_lines")[0] > 1, f"{limit}/{keys}"
    # The planner setting is the call's own.
    assert (await session.execute(text("SELECT current_setting('enable_nestloop')"))).scalar_one() == "on"
