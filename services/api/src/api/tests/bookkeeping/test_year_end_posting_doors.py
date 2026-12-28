"""The doors engine.ts gained at f55bc8614 for functions that post a prepared draft with their own rows
(commitAssetComponentReplacement, commitAssetValueAdjustment, commitDeferredTax, commitK3Transition; commitContractRevenue
is test_commit_contract_revenue.py), on real Postgres, and the small additions beside them: the kvittning door, the
opening-balance replacement's business events, the disposal's ceiling and typed refusals, and the SIE voucher whose
source number the year already holds.

Accounted covers the asset and deferred tax functions from their callers (component-service, the pg suites of assets
and closing), whose ports come with those modules; these cases pin the functions and the doors themselves.
"""

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import engine, journal_rpc
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.service import (
  AssetComponentRefusedError,
  AssetComponentsChangedError,
  AssetOpeningChangedError,
  AssetValueAdjustmentBlockedError,
  BookkeepingDatabaseError,
  DeferredTaxAlreadyPostedError,
  K3TransitionBlockedError,
  SIESourceVoucherTakenError,
  UnattendedCommitLimitExceededError,
)
from api.common.db import DBContext, set_session_context
from api.parties import setoff_rpc
from api.sie import service as sie
from api.tests.bookkeeping.engine_api05 import Emitted, entry_row, record_events
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, insert_fiscal_period, insert_user, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

YEAR_END = date(2026, 12, 31)


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> Emitted:
  return record_events(monkeypatch)


async def rows(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text(sql), params)).mappings()]


async def k3_company(session: AsyncSession) -> Seeded:
  s = await seed_company(session)
  await session.execute(text("UPDATE companies SET accounting_framework = 'k3' WHERE id = :c"), {"c": s.company_id})
  await session.execute(text("UPDATE fiscal_period_frameworks SET framework = 'k3' WHERE fiscal_period_id = :p"), {"p": s.fiscal_period_id})
  return s


async def draft(session: AsyncSession, s: Seeded, lines: list[tuple[str, float, float]], on: date = YEAR_END, source_type: str = "system") -> dict[str, Any]:
  entry_id = await insert_draft_journal_entry(session, s, entry_date=on, source_type=source_type)
  for account, debit, credit in lines:
    await session.execute(
      text("INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount) VALUES (:e, :a, :d, :c)"),
      {"e": entry_id, "a": account, "d": Decimal(str(debit)), "c": Decimal(str(credit))},
    )
  return {"id": str(entry_id), "fiscal_period_id": str(s.fiscal_period_id)}


async def insert_asset(session: AsyncSession, s: Seeded) -> str:
  return str(
    await scalar(
      session,
      "INSERT INTO assets (user_id, company_id, name, category, acquisition_date, acquisition_cost, salvage_value, useful_life_months,"
      + " depreciation_method, bas_asset_account, bas_accumulated_account, bas_expense_account)"
      + " VALUES (:u, :c, 'Maskin', 'machinery', '2026-01-01', 100000, 0, 60, 'linear', '1210', '1219', '7832') RETURNING id",
      u=s.user_id,
      c=s.company_id,
    )
  )


async def insert_component(session: AsyncSession, s: Seeded, asset_id: str, name: str = "Motor") -> str:
  return str(
    await scalar(
      session,
      "INSERT INTO asset_components (user_id, company_id, asset_id, name, cost, useful_life_months, acquisition_date, sort_order)"
      + " VALUES (:u, :c, CAST(:a AS uuid), :name, 50000, 60, '2026-01-01', 3) RETURNING id",
      u=s.user_id,
      c=s.company_id,
      a=asset_id,
      name=name,
    )
  )


async def assert_cancelled(session: AsyncSession, emitted: Emitted, entry_id: str) -> None:
  row = await entry_row(session, entry_id)
  assert (row["status"], row["voucher_number"]) == ("cancelled", 0)
  assert emitted.of("journal_entry.committed") == []


async def assert_posted(session: AsyncSession, emitted: Emitted, entry: dict[str, Any], entry_id: str) -> None:
  assert (entry["id"], entry["status"], entry["voucher_number"], entry["commit_method"]) == (entry_id, "posted", 1, "user_accept")
  assert [payload.entry["id"] for payload in emitted.of("journal_entry.committed")] == [entry_id]


REPLACEMENT_LINES = [("7832", 5000.0, 0.0), ("1219", 5000.0, 0.0), ("7970", 45000.0, 0.0), ("1219", 0.0, 5000.0), ("1210", 0.0, 50000.0)]


def replacement(asset_id: str, component_id: str) -> dict[str, Any]:
  return {
    "asset_id": asset_id,
    "component_id": component_id,
    "derecognised_at": "2026-06-30",
    "depreciation_to_date": 5000,
    "accumulated_cleared": 5000,
    "new_component": {
      "name": "Ny motor",
      "cost": 60000.5,
      "useful_life_months": 84,
      "salvage_value": 0,
      "acquisition_date": None,
      "depreciation_start_date": None,
    },
  }


class TestCommitAssetComponentReplacement:
  async def test_posts_the_voucher_and_replaces_the_component(self, session: AsyncSession, emitted: Emitted) -> None:
    s = await k3_company(session)
    asset_id = await insert_asset(session, s)
    component = await insert_component(session, s, asset_id)
    d = await draft(session, s, REPLACEMENT_LINES, date(2026, 6, 30))

    result = await engine.commit_asset_component_replacement(session, s.company_id, s.user_id, d, replacement(asset_id, component))

    await assert_posted(session, emitted, result["entry"], d["id"])
    old, new = await rows(
      session,
      "SELECT id::text, name, cost, derecognised_at::text, derecognition_journal_entry_id::text AS je, derecognition_depreciation AS charge,"
      + " acquisition_date::text, replaces_component_id::text AS replaces, sort_order"
      + " FROM asset_components WHERE asset_id = CAST(:a AS uuid) ORDER BY derecognised_at",
      a=asset_id,
    )
    assert (old["derecognised_at"], old["je"], old["charge"]) == ("2026-06-30", d["id"], 5000)
    assert new == {
      "id": result["newComponentId"],
      "name": "Ny motor",
      "cost": Decimal("60000.50"),
      "derecognised_at": None,
      "je": None,
      "charge": 0,
      "acquisition_date": "2026-06-30",
      "replaces": component,
      "sort_order": 3,
    }
    # The derecognition flag does not outlive the function.
    assert await scalar(session, "SELECT coalesce(current_setting('gnubok.asset_component_derecognition', true), '')") == ""

  @pytest.mark.parametrize(
    ("overrides", "code"),
    [
      pytest.param({"new_component": None}, "ASSET_LAST_COMPONENT", id="the last component without a replacement"),
      pytest.param({"accumulated_cleared": 9000}, "ASSET_COMPONENT_STATE_CHANGED", id="another accumulated depreciation than the register's"),
      pytest.param({"component_id": str(uuid4())}, "ASSET_COMPONENT_NOT_FOUND", id="an unknown component"),
    ],
  )
  async def test_a_refusal_cancels_the_draft_and_names_its_code(self, session: AsyncSession, emitted: Emitted, overrides: dict[str, Any], code: str) -> None:
    s = await k3_company(session)
    asset_id = await insert_asset(session, s)
    component = await insert_component(session, s, asset_id)
    d = await draft(session, s, REPLACEMENT_LINES, date(2026, 6, 30))
    with pytest.raises(AssetComponentRefusedError) as raised:
      await engine.commit_asset_component_replacement(session, s.company_id, s.user_id, d, {**replacement(asset_id, component), **overrides})
    assert raised.value.code == code
    await assert_cancelled(session, emitted, d["id"])

  async def test_a_component_taken_off_twice_is_no_longer_active(self, session: AsyncSession) -> None:
    s = await k3_company(session)
    asset_id = await insert_asset(session, s)
    component = await insert_component(session, s, asset_id)
    for expected in (None, "ASSET_COMPONENT_NOT_ACTIVE"):
      d = await draft(session, s, REPLACEMENT_LINES, date(2026, 6, 30))
      if expected is None:
        await engine.commit_asset_component_replacement(session, s.company_id, s.user_id, d, replacement(asset_id, component))
        continue
      with pytest.raises(AssetComponentRefusedError) as raised:
        await engine.commit_asset_component_replacement(session, s.company_id, s.user_id, d, replacement(asset_id, component))
      assert raised.value.code == expected

  async def test_a_voucher_that_does_not_book_the_component_is_a_database_error(self, session: AsyncSession, emitted: Emitted) -> None:
    s = await k3_company(session)
    asset_id = await insert_asset(session, s)
    component = await insert_component(session, s, asset_id)
    d = await draft(session, s, [("7832", 5000, 0), ("1210", 0, 5000)], date(2026, 6, 30))
    with pytest.raises(BookkeepingDatabaseError, match=r"does not match the component \(cost 50000.00, charge 5000, accumulated 5000\)"):
      await engine.commit_asset_component_replacement(session, s.company_id, s.user_id, d, replacement(asset_id, component))
    await assert_cancelled(session, emitted, d["id"])

  async def test_a_signed_in_viewer_is_refused(self, session: AsyncSession) -> None:
    s = await k3_company(session)
    asset_id = await insert_asset(session, s)
    component = await insert_component(session, s, asset_id)
    d = await draft(session, s, REPLACEMENT_LINES, date(2026, 6, 30))
    stranger = await insert_user(session)
    await set_session_context(session, DBContext(user_id=stranger, company_id=s.company_id))
    with pytest.raises(BookkeepingDatabaseError) as raised:
      await engine.commit_asset_component_replacement(session, s.company_id, stranger, d, replacement(asset_id, component))
    assert raised.value.pgCode == "42501"


def adjustment(asset_id: str, amount: float = 20000, kind: str = "impairment", **overrides: Any) -> dict[str, Any]:
  return {
    "asset_id": asset_id,
    "kind": kind,
    "adjustment_date": "2026-12-31",
    "amount": amount,
    "recoverable_amount": 80000,
    "reason": " Skadad i brand ",
    "expense_account": "7730",
    "accumulated_account": "1218",
    **overrides,
  }


def write_down(amount: float) -> list[tuple[str, float, float]]:
  return [("7730", amount, 0), ("1218", 0, amount)]


def reversal(amount: float) -> list[tuple[str, float, float]]:
  return [("1218", amount, 0), ("7730", 0, amount)]


class TestCommitAssetValueAdjustment:
  async def test_posts_a_write_down_then_its_reversal_up_to_what_was_written_down(self, session: AsyncSession, emitted: Emitted) -> None:
    s = await k3_company(session)
    asset_id = await insert_asset(session, s)
    d = await draft(session, s, write_down(20000))
    result = await engine.commit_asset_value_adjustment(session, s.company_id, s.user_id, d, adjustment(asset_id))
    await assert_posted(session, emitted, result["entry"], d["id"])

    too_much = await draft(session, s, reversal(20001))
    with pytest.raises(AssetValueAdjustmentBlockedError) as raised:
      await engine.commit_asset_value_adjustment(session, s.company_id, s.user_id, too_much, adjustment(asset_id, 20001, "impairment_reversal"))
    assert raised.value.reason == "exceeds_write_down"

    back = await draft(session, s, reversal(20000))
    await engine.commit_asset_value_adjustment(session, s.company_id, s.user_id, back, adjustment(asset_id, 20000, "impairment_reversal"))
    booked = await rows(
      session,
      "SELECT kind, amount, recoverable_amount, reason, component_id, journal_entry_id::text AS je"
      + " FROM asset_value_adjustments WHERE asset_id = CAST(:a AS uuid) ORDER BY kind",
      a=asset_id,
    )
    common = {"amount": 20000, "recoverable_amount": 80000, "reason": "Skadad i brand", "component_id": None}
    assert booked == [{"kind": "impairment", **common, "je": d["id"]}, {"kind": "impairment_reversal", **common, "je": back["id"]}]

  async def test_spreads_a_component_assets_write_down_over_its_components(self, session: AsyncSession) -> None:
    s = await k3_company(session)
    asset_id = await insert_asset(session, s)
    first, second = await insert_component(session, s, asset_id), await insert_component(session, s, asset_id, "Hytt")
    split = [{"component_id": first, "amount": 12500.25}, {"component_id": second, "amount": 7499.75}]
    d = await draft(session, s, write_down(20000))
    await engine.commit_asset_value_adjustment(session, s.company_id, s.user_id, d, adjustment(asset_id, components=split))
    booked = await rows(session, "SELECT component_id::text AS c, amount FROM asset_value_adjustments WHERE asset_id = CAST(:a AS uuid)", a=asset_id)
    assert {r["c"]: r["amount"] for r in booked} == {first: Decimal("12500.25"), second: Decimal("7499.75")}

  @pytest.mark.parametrize(
    ("components", "reason"),
    [
      pytest.param(None, "components_changed", id="no split"),
      pytest.param(lambda k: [{"component_id": str(uuid4()), "amount": 60000}], "components_changed", id="an unknown component"),
      pytest.param(lambda k: [{"component_id": k, "amount": 30000}, {"component_id": k, "amount": 30000}], "components_changed", id="one twice"),
      pytest.param(lambda k: [{"component_id": k, "amount": 60000}], "exceeds_carrying_amount", id="more than it carries"),
    ],
  )
  async def test_refuses_a_split_the_components_do_not_bear(
    self, session: AsyncSession, emitted: Emitted, components: Callable[[str], Any] | None, reason: str
  ) -> None:
    s = await k3_company(session)
    asset_id = await insert_asset(session, s)
    component = await insert_component(session, s, asset_id)
    d = await draft(session, s, write_down(60000))
    split = components(component) if components else None
    with pytest.raises(AssetValueAdjustmentBlockedError) as raised:
      await engine.commit_asset_value_adjustment(session, s.company_id, s.user_id, d, adjustment(asset_id, 60000, components=split))
    assert raised.value.reason == reason
    await assert_cancelled(session, emitted, d["id"])

  @pytest.mark.parametrize(
    ("overrides", "amount", "reason"),
    [
      pytest.param({}, 100001, "exceeds_carrying_amount", id="more than the asset carries"),
      pytest.param({"adjustment_date": "2026-11-30"}, 20000, "not_at_balance_sheet_date", id="off the balansdag"),
    ],
  )
  async def test_names_the_block(self, session: AsyncSession, emitted: Emitted, overrides: dict[str, Any], amount: float, reason: str) -> None:
    s = await k3_company(session)
    asset_id = await insert_asset(session, s)
    d = await draft(session, s, write_down(amount))
    with pytest.raises(AssetValueAdjustmentBlockedError) as raised:
      await engine.commit_asset_value_adjustment(session, s.company_id, s.user_id, d, adjustment(asset_id, amount, **overrides))
    assert raised.value.reason == reason
    await assert_cancelled(session, emitted, d["id"])

  async def test_a_missing_reason_is_a_database_error(self, session: AsyncSession, emitted: Emitted) -> None:
    s = await k3_company(session)
    d = await draft(session, s, write_down(20000))
    with pytest.raises(BookkeepingDatabaseError, match="A write-down needs its reason") as raised:
      await engine.commit_asset_value_adjustment(session, s.company_id, s.user_id, d, adjustment(await insert_asset(session, s), reason="  "))
    assert (raised.value.operation, raised.value.pgCode) == ("commit_asset_value_adjustment", "23514")
    await assert_cancelled(session, emitted, d["id"])


def item(deferred_tax: float = 2060, **overrides: Any) -> dict[str, Any]:
  return {
    "kind": "building",
    "label": " Kontorshus ",
    "carrying_amount": 110000,
    "tax_value": 100000,
    "temporary_difference": 10000,
    "tax_rate": 0.206,
    "deferred_tax": deferred_tax,
    **overrides,
  }


DEFERRED_TAX_LINES = [("8940", 2060.0, 0.0), ("2240", 0.0, 2060.0)]


class TestCommitDeferredTax:
  async def test_posts_the_change_with_the_items_it_came_from_and_only_once(self, session: AsyncSession, emitted: Emitted) -> None:
    s = await k3_company(session)
    d = await draft(session, s, DEFERRED_TAX_LINES, source_type="year_end")
    posting = {"closing": 2060, "change": 2060, "items": [item(), item(0, kind="manual", label="Garanti", reason=" ")]}
    result = await engine.commit_deferred_tax(session, s.company_id, s.user_id, d, posting)
    await assert_posted(session, emitted, result["entry"], d["id"])
    booked = await rows(
      session,
      "SELECT kind, label, tax_rate, deferred_tax, reason, sort_order FROM deferred_tax_items WHERE journal_entry_id = CAST(:e AS uuid) ORDER BY sort_order",
      e=d["id"],
    )
    assert booked == [
      {"kind": "building", "label": "Kontorshus", "tax_rate": Decimal("0.20600"), "deferred_tax": 2060, "reason": None, "sort_order": 0},
      {"kind": "manual", "label": "Garanti", "tax_rate": Decimal("0.20600"), "deferred_tax": 0, "reason": None, "sort_order": 1},
    ]

    again = await draft(session, s, DEFERRED_TAX_LINES, source_type="year_end")
    with pytest.raises(DeferredTaxAlreadyPostedError):
      await engine.commit_deferred_tax(session, s.company_id, s.user_id, again, posting)
    assert (await entry_row(session, again["id"]))["status"] == "cancelled"

  @pytest.mark.parametrize(
    ("posting", "message"),
    [
      pytest.param({"closing": 2060, "change": 2000, "items": [item()]}, "does not book the deferred tax change 2000", id="another change"),
      pytest.param({"closing": 2000, "change": 2060, "items": [item()]}, "do not sum to the closing deferred tax 2000", id="items off the closing"),
      pytest.param({"closing": 2060, "change": 2060, "items": [item(kind="loss_carryforward")]}, "K3 29.29", id="a loss without its reason"),
      pytest.param({"closing": 2060, "change": 2060, "items": [item(tax_rate="0.206")]}, "Invalid deferred tax item", id="a rate as text"),
      pytest.param({"closing": 2060, "change": 2060, "items": None}, "must be an array", id="no items"),
    ],
  )
  async def test_a_posting_that_does_not_add_up_is_refused(self, session: AsyncSession, emitted: Emitted, posting: dict[str, Any], message: str) -> None:
    s = await k3_company(session)
    d = await draft(session, s, DEFERRED_TAX_LINES, source_type="year_end")
    with pytest.raises(BookkeepingDatabaseError, match=message):
      await engine.commit_deferred_tax(session, s.company_id, s.user_id, d, posting)
    await assert_cancelled(session, emitted, d["id"])

  async def test_a_k2_year_has_no_deferred_tax(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    d = await draft(session, s, DEFERRED_TAX_LINES, source_type="year_end")
    with pytest.raises(BookkeepingDatabaseError, match="DEFERRED_TAX_NOT_APPLICABLE"):
      await engine.commit_deferred_tax(session, s.company_id, s.user_id, d, {"closing": 2060, "change": 2060, "items": [item()]})


class TestCommitK3Transition:
  POSTING: dict[str, Any] = {"equityAccount": "2091", "openingDeferredTax": 2060, "deferredTaxChange": 2060, "items": [item()]}
  LINES = (("2091", 2060.0, 0.0), ("2240", 0.0, 2060.0))

  async def started(self, session: AsyncSession) -> Seeded:
    s = await k3_company(session)
    await insert_fiscal_period(session, s.user_id, s.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
    await session.execute(text("INSERT INTO k3_transitions (company_id, fiscal_period_id) VALUES (:c, :p)"), {"c": s.company_id, "p": s.fiscal_period_id})
    return s

  async def test_posts_the_transition_voucher_and_a_second_commit_is_blocked(self, session: AsyncSession, emitted: Emitted) -> None:
    s = await self.started(session)
    d = await draft(session, s, list(self.LINES), date(2026, 1, 1))
    result = await engine.commit_k3_transition(session, s.company_id, s.user_id, d, self.POSTING)
    await assert_posted(session, emitted, result["entry"], d["id"])
    assert await scalar(session, "SELECT journal_entry_id FROM k3_transitions WHERE company_id = :c", c=s.company_id) == UUID(d["id"])

    again = await draft(session, s, list(self.LINES), date(2026, 1, 1))
    with pytest.raises(K3TransitionBlockedError) as raised:
      await engine.commit_k3_transition(session, s.company_id, s.user_id, again, self.POSTING)
    assert raised.value.reason == "committed"
    assert (await entry_row(session, again["id"]))["status"] == "cancelled"

  async def test_a_transition_that_was_never_started_is_blocked(self, session: AsyncSession, emitted: Emitted) -> None:
    s = await k3_company(session)
    d = await draft(session, s, list(self.LINES), date(2026, 1, 1))
    with pytest.raises(K3TransitionBlockedError):
      await engine.commit_k3_transition(session, s.company_id, s.user_id, d, self.POSTING)
    await assert_cancelled(session, emitted, d["id"])

  async def test_a_result_account_on_the_voucher_is_a_database_error(self, session: AsyncSession, emitted: Emitted) -> None:
    s = await self.started(session)
    d = await draft(session, s, [("8940", 2060, 0), ("2240", 0, 2060)], date(2026, 1, 1))
    with pytest.raises(BookkeepingDatabaseError, match="books balance sheet accounts against 2091 only"):
      await engine.commit_k3_transition(session, s.company_id, s.user_id, d, self.POSTING)
    await assert_cancelled(session, emitted, d["id"])


async def test_the_kvittning_door_hands_the_set_off_to_its_function_and_returns_the_answer(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  seen: dict[str, Any] = {}

  async def book(_session: AsyncSession, *args: Any, **kwargs: Any) -> dict[str, Any]:
    seen.update(args=args, kwargs=kwargs)
    return {"ok": False, "code": "SETOFF_STALE"}

  monkeypatch.setattr(setoff_rpc, "book_counterparty_setoff", book)
  company, setoff, invoice, supplier_invoice, user = (uuid4() for _ in range(5))
  params = {"setoff_id": str(setoff), "invoice_id": str(invoice), "supplier_invoice_id": str(supplier_invoice)}
  params |= {"amount": Decimal("125.5"), "setoff_date": "2026-05-06", "note": None}
  handed = (company, setoff, invoice, supplier_invoice, Decimal("125.5"), date(2026, 5, 6), None, user)

  answer = await engine.commit_counterparty_setoff(session, str(company), str(user), {**params, "business_events": {"ids": ["e"], "mode": "shadow"}})
  assert answer == {"ok": False, "code": "SETOFF_STALE"}
  assert seen == {"args": handed, "kwargs": {"event_ids": ["e"], "event_mode": "shadow"}}
  await engine.commit_counterparty_setoff(session, str(company), str(user), params)
  assert seen == {"args": handed, "kwargs": {"event_ids": None, "event_mode": None}}


@pytest.mark.parametrize("linked", [True, False])
async def test_the_opening_balance_replacement_hands_on_the_events_only_when_given(
  session: AsyncSession, monkeypatch: pytest.MonkeyPatch, linked: bool
) -> None:
  s = await seed_company(session)
  seen: list[dict[str, Any]] = []

  async def replace(*_: Any, **kwargs: Any) -> list[dict[str, Any]]:
    seen.append(kwargs)
    raise journal_rpc.RpcError("stop", "PT409")

  monkeypatch.setattr(sie, "commit_opening_balance_replacement", replace)
  lines = [{"account_number": "1930", "debit_amount": 1, "credit_amount": 0}, {"account_number": "2010", "debit_amount": 0, "credit_amount": 1}]
  input_ = {"fiscal_period_id": str(s.fiscal_period_id), "entry_date": "2026-01-01", "description": "IB", "source_type": "opening_balance", "lines": lines}
  options = {"businessEvents": {"ids": ["ib", None], "mode": "strict"}} if linked else None
  with pytest.raises(BookkeepingDatabaseError):
    await engine.replace_opening_balance_entry(session, s.company_id, s.user_id, str(uuid4()), input_, options)
  assert seen == [{"event_ids": ["ib", None], "event_mode": "strict"} if linked else {}]


class TestCommitAssetDisposal:
  async def test_a_draft_above_the_keys_unattended_ceiling_is_refused_before_the_function(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*_: Any) -> None:
      raise AssertionError("the disposal was committed")

    monkeypatch.setattr(journal_rpc, "commit_asset_disposal", never)
    s = await seed_company(session)
    d = await draft(session, s, write_down(20000))

    async def dispose() -> Any:
      return await engine.commit_asset_disposal(session, s.company_id, s.user_id, d["id"], {"asset_id": str(uuid4())})

    with pytest.raises(UnattendedCommitLimitExceededError):
      await run_with_actor(CommitActor(type="api_key", label="CI", unattended_commit_limit=Decimal(100)), dispose)
    assert (await entry_row(session, d["id"]))["status"] == "draft"

  @pytest.mark.parametrize(
    ("message", "error"),
    [("ASSET_OPENING_CHANGED", AssetOpeningChangedError), ("ASSET_COMPONENTS_CHANGED", AssetComponentsChangedError)],
  )
  async def test_a_register_that_moved_is_a_typed_refusal(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, message: str, error: type[Exception]
  ) -> None:
    async def refuse(*_: Any) -> None:
      raise journal_rpc.RpcError(message, "PT409")

    monkeypatch.setattr(journal_rpc, "commit_asset_disposal", refuse)
    with pytest.raises(error):
      await engine.commit_asset_disposal(session, uuid4(), uuid4(), None, {"asset_id": str(uuid4())})


class _UniqueViolation(Exception):
  sqlstate = "23505"
  message = 'duplicate key value violates unique constraint "journal_import_source_owned_idx"'
  detail = (
    "Key (company_id, fiscal_period_id, source_voucher_series, source_voucher_number)"
    + "=(6b3f0c1e-0000-4000-8000-000000000001, 6b3f0c1e-0000-4000-8000-000000000002, A, 762) already exists."
  )


@pytest.mark.parametrize("wrapped", [True, False])
async def test_an_sie_voucher_the_year_already_holds_is_its_own_error(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, wrapped: bool) -> None:
  async def chunk(*_: Any) -> None:
    refused = DBAPIError("statement", {}, _UniqueViolation())
    if wrapped:
      raise journal_rpc.RpcError(_UniqueViolation.message, "23505") from refused
    raise refused

  monkeypatch.setattr(sie, "import_sie_chunk", chunk)
  job = {"company_id": "c", "id": "i", "worker_id": "w", "job_attempt": 1}
  with pytest.raises(SIESourceVoucherTakenError) as raised:
    await engine.commit_sie_import_chunk(session, job, 1, "vouchers")
  assert raised.value.voucherRef == "A762"
