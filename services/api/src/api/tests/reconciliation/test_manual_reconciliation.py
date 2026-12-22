"""src/lib/reconciliation/__tests__/manual-reconciliation.test.ts. The fiscal period and the chart rows are real; reports'
four readers (trial balance, AR ledger, supplier ledger, vacation liability) are replaced with the results the TS mocked, as the TS did
(they are reports' PortStubs until reports lands)."""

import re
from typing import Any

import pytest
from api.reconciliation.manual_reconciliation import (
  BalanceSheetSnapshot,
  build_manual_status,
  get_manual_reconciliation_status,
  list_manual_accounts,
  load_balance_sheet_snapshot,
  load_specification_amounts,
)
from api.reports import ledgers
from api.reports import service as reports
from api.tests.fixtures.pg import Seeded
from api.tests.reconciliation.conftest import Recorder
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def tb_row(account_number: str, account_name: str, account_class: int, opening: int, movement: int) -> dict[str, Any]:
  closing = opening + movement
  return {
    "account_number": account_number,
    "account_name": account_name,
    "account_class": account_class,
    "opening_debit": opening if opening > 0 else 0,
    "opening_credit": -opening if opening < 0 else 0,
    "period_debit": movement if movement > 0 else 0,
    "period_credit": -movement if movement < 0 else 0,
    "closing_debit": closing if closing > 0 else 0,
    "closing_credit": -closing if closing < 0 else 0,
  }


TB_ROWS = [
  tb_row("1510", "Kundfordringar", 1, 8000, 4000),
  tb_row("1930", "Företagskonto", 1, 50000, -12000),
  tb_row("1630", "Skattekonto", 1, 1200, 300),
  tb_row("2350", "Banklån", 2, -260000, 10000),
  tb_row("2440", "Leverantörsskulder", 2, -6000, -1500),
  tb_row("2920", "Semesterlöneskuld", 2, -30000, -2000),
  tb_row("2990", "Övriga upplupna kostnader", 2, 0, 0),
  tb_row("3001", "Försäljning", 3, 0, -90000),
]

PERIOD = {"id": "fy-2026", "name": "Räkenskapsår 2026", "period_start": "2026-01-01", "period_end": "2026-12-31"}


def snapshot() -> BalanceSheetSnapshot:
  rows: dict[str, dict[str, Any]] = {}
  for r in TB_ROWS:
    if r["account_class"] > 2:
      continue
    rows[r["account_number"]] = {
      "account_number": r["account_number"],
      "account_name": r["account_name"],
      "opening_balance": r["opening_debit"] - r["opening_credit"],
      "movement": r["period_debit"] - r["period_credit"],
      "closing_balance": r["closing_debit"] - r["closing_credit"],
    }
  return BalanceSheetSnapshot(period=PERIOD, as_of="2026-07-31", rows=rows)


class Reports:
  def __init__(self) -> None:
    self.trial_balance = Recorder({"rows": TB_ROWS})
    self.ar = Recorder({"total_outstanding": 12000, "unconverted_fx_count": 0})
    self.ap = Recorder({"total_outstanding": 7000, "unconverted_fx_count": 1})
    self.vacation = Recorder({"rows": [], "totals": {"accruedAmount": 32000, "accruedAvgifter": 10054, "totalLiability": 42054}, "asOfDate": "2026-07-31"})


@pytest.fixture
def mocks(monkeypatch: pytest.MonkeyPatch) -> Reports:
  r = Reports()
  monkeypatch.setattr(reports, "generate_trial_balance", r.trial_balance)
  monkeypatch.setattr(ledgers, "generate_ar_ledger", r.ar)
  monkeypatch.setattr(ledgers, "generate_supplier_ledger", r.ap)
  monkeypatch.setattr(reports, "generate_vacation_liability", r.vacation)
  return r


async def chart_account(session: AsyncSession, s: Seeded, number: str, name: str, account_class: int) -> None:
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
      VALUES (:u, :c, :a, :name, :cls, 'liability', 'credit')
    """),
    {"u": s.user_id, "c": s.company_id, "a": number, "name": name, "cls": account_class},
  )


def subset(actual: dict[str, Any], expected: dict[str, Any]) -> None:
  """toMatchObject: every expected key, recursively."""
  for key, value in expected.items():
    if isinstance(value, dict):
      subset(actual[key], value)
    else:
      assert actual[key] == value, key


class TestLoadBalanceSheetSnapshot:
  async def test_reads_the_period_containing_the_date_and_the_trial_balance_through_it_class_1_2_only(
    self, session: AsyncSession, tenant: Seeded, mocks: Reports
  ) -> None:
    snap = await load_balance_sheet_snapshot(session, tenant.company_id, "2026-07-31")
    args, kwargs = mocks.trial_balance.calls[0]
    assert (args[1:], kwargs) == ((tenant.company_id, str(tenant.fiscal_period_id)), {"closing_entry": "include", "to_date": "2026-07-31"})
    assert snap is not None
    assert "3001" not in snap.rows
    assert snap.rows["2350"] == {
      "account_number": "2350",
      "account_name": "Banklån",
      "opening_balance": -260000,
      "movement": 10000,
      "closing_balance": -250000,
    }

  async def test_returns_none_when_no_fiscal_period_covers_the_date(self, session: AsyncSession, tenant: Seeded, mocks: Reports) -> None:
    assert await load_balance_sheet_snapshot(session, tenant.company_id, "2019-12-31") is None
    assert mocks.trial_balance.calls == []


class TestBuildManualStatus:
  async def test_compares_a_liability_against_its_specification_in_ledger_sign_and_carries_the_balances(self) -> None:
    snap = snapshot()
    s = build_manual_status(snap.rows["2440"], snap, {"2440": {"amount": -7000, "unconverted_fx_count": 1}})
    subset(
      s,
      {
        "account_key": "manual:2440",
        "kind": "manual",
        "as_of": "2026-07-31T00:00:00.000Z",
        "external_balance": -7000,
        "ledger_balance": -7500,
        "difference": -500,
        "unexplained_difference": -500,
        "is_reconciled": False,
        "manual": {
          "period_id": "fy-2026",
          "opening_balance": -6000,
          "movement": -1500,
          "closing_balance": -7500,
          "specification": {"provider": "ap", "amount": -7000, "unconverted_fx_count": 1},
        },
      },
    )
    assert [line["key"] for line in s["bridge"]] == ["specification", "opening_balance", "movement", "ledger_balance"]
    assert re.search("per 2026-07-31$", s["bridge"][0]["label_sv"])

  async def test_leaves_the_outside_side_unknown_for_an_account_without_a_specification(self) -> None:
    snap = snapshot()
    s = build_manual_status(snap.rows["2350"], snap, {})
    subset(s, {"external_balance": None, "difference": None, "unexplained_difference": None, "is_reconciled": False})
    assert s["manual"]["specification"] is None
    assert [line["key"] for line in s["bridge"]] == ["opening_balance", "movement", "ledger_balance"]


class TestGetManualReconciliationStatus:
  async def test_computes_the_reskontra_specification_only_for_its_account(self, session: AsyncSession, tenant: Seeded, mocks: Reports) -> None:
    s = await get_manual_reconciliation_status(session, tenant.company_id, "1510", as_of="2026-07-31")
    assert s is not None
    subset(s, {"external_balance": 12000, "ledger_balance": 12000, "difference": 0, "is_reconciled": True})
    assert [(args[1:], kwargs) for args, kwargs in mocks.ar.calls] == [((tenant.company_id, "2026-07-31"), {"strict": True})]
    assert mocks.ap.calls == []
    assert mocks.vacation.calls == []

  async def test_resolves_a_dormant_balance_account_from_the_chart_as_a_zero_row_and_refuses_a_result_account(
    self, session: AsyncSession, tenant: Seeded, mocks: Reports
  ) -> None:
    await chart_account(session, tenant, "2390", "Övriga långfristiga skulder", 2)
    s = await get_manual_reconciliation_status(session, tenant.company_id, "2390", as_of="2026-07-31")
    assert s is not None
    subset(s, {"account_number": "2390", "ledger_balance": 0, "external_balance": None})

    # 3001 is in the trial balance but is class 3: the snapshot drops it and the chart says it is a result account.
    await chart_account(session, tenant, "3001", "Försäljning", 3)
    assert await get_manual_reconciliation_status(session, tenant.company_id, "3001", as_of="2026-07-31") is None

  async def test_falls_back_to_an_unknown_outside_side_when_a_specification_source_fails(self, session: AsyncSession, tenant: Seeded, mocks: Reports) -> None:
    mocks.vacation.result = RuntimeError("salary module down")
    s = await get_manual_reconciliation_status(session, tenant.company_id, "2920", as_of="2026-07-31")
    assert s is not None
    subset(s, {"external_balance": None, "unexplained_difference": None})
    assert s["manual"]["specification"] is None


class TestLoadSpecificationAmounts:
  async def test_reads_the_specifications_once_per_snapshot_and_account_set(self, session: AsyncSession, tenant: Seeded, mocks: Reports) -> None:
    """Not a TS case: pins the shared read (the list and its caller hold the same snapshot)."""
    snap = snapshot()
    first = await load_specification_amounts(session, tenant.company_id, snap, {"2440"})
    assert await load_specification_amounts(session, tenant.company_id, snap, {"2440"}) == first
    assert len(mocks.ap.calls) == 1
    listed = await list_manual_accounts(session, tenant.company_id, as_of="2026-07-31", exclude={"1510", "2920"}, signoffs={}, balance_sheet=snap)
    assert "2440" in [a["account_number"] for a in listed]
    assert (len(mocks.ap.calls), len(mocks.trial_balance.calls)) == (1, 0)
    await load_specification_amounts(session, tenant.company_id, snapshot(), {"2440"})
    assert len(mocks.ap.calls) == 2


class TestListManualAccounts:
  async def test_lists_balance_accounts_with_a_balance_or_movement_minus_the_fed_ones_plus_signed_dormant_ones_with_states(
    self, session: AsyncSession, tenant: Seeded, mocks: Reports
  ) -> None:
    signoffs: dict[str, dict[str, Any] | None] = {
      "manual:2350": {"through_date": "2026-07-31"},
      "manual:2990": {"through_date": "2026-06-30"},
      "bank:11111111-1111-4111-8111-111111111111": {"through_date": "2026-07-31"},
    }
    accounts = await list_manual_accounts(session, tenant.company_id, as_of="2026-07-31", exclude={"1930", "1630"}, signoffs=signoffs)
    assert [a["account_number"] for a in accounts] == ["1510", "2350", "2440", "2920", "2990"]
    by_no = {a["account_number"]: a for a in accounts}
    # Specification agrees: reconciled without a sign-off.
    assert by_no["1510"]["status"]["state"] == "reconciled"
    # Specification differs by 500: open.
    subset(by_no["2440"]["status"], {"state": "open", "unexplained_difference": -500})
    # No specification, but signed through the balansdag: reconciled.
    subset(by_no["2350"], {"signed_off_through": "2026-07-31", "status": {"state": "reconciled"}})
    # Vacation liability from payroll: 2920 booked -32000 vs -32000 accrued.
    subset(by_no["2920"]["status"], {"state": "reconciled", "unexplained_difference": 0})
    # Dormant but once signed: listed, not attested for this date.
    subset(by_no["2990"], {"signed_off_through": "2026-06-30", "status": {"state": "open"}})
    assert by_no["2990"]["source"] == {"type": "manual", "synced_at": None, "stale": False}
    # One trial balance read, one read per specification source.
    assert (len(mocks.trial_balance.calls), len(mocks.ar.calls), len(mocks.ap.calls), len(mocks.vacation.calls)) == (1, 1, 1, 1)

  async def test_skips_the_specification_reads_when_statuses_are_not_wanted(self, session: AsyncSession, tenant: Seeded, mocks: Reports) -> None:
    accounts = await list_manual_accounts(session, tenant.company_id, as_of="2026-07-31", exclude=set(), signoffs={}, with_status=False)
    assert accounts and all(a["status"] is None for a in accounts)
    assert mocks.ar.calls == []

  async def test_returns_nothing_when_no_period_covers_the_date(self, session: AsyncSession, tenant: Seeded, mocks: Reports) -> None:
    assert await list_manual_accounts(session, tenant.company_id, as_of="2019-12-31", exclude=set(), signoffs={}) == []
