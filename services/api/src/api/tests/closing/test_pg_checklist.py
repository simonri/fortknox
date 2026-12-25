"""Port of src/lib/bokslut/__tests__/checklist.test.ts (11 cases): the bokslut checklist, its reads and writes against
Postgres."""

import re
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import year_end_service
from api.bookkeeping.journal_rpc import RpcError
from api.closing import checklist
from api.closing.checklist import (
  BOKSLUT_CHECKLIST,
  STOCK_COUNT_HREF,
  BokslutChecklist,
  BokslutChecklistError,
  ChecklistItem,
  ChecklistPeriod,
  ChecklistReadiness,
  assemble_checklist,
  build_bokslut_checklist,
  compute_auto_states,
  set_checklist_item,
)
from api.settings import settings
from api.tests.bookkeeping.journal_fixtures import Calls, replace
from api.tests.fixtures.pg import as_user, insert_company_member, insert_user, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

type Row = dict[str, Any]

PERIOD: ChecklistPeriod = {"id": "fy-2026", "name": "Räkenskapsår 2026", "period_start": "2026-01-01", "period_end": "2026-12-31"}
K3_ONLY = ("depreciation_review", "component_review", "deferred_tax")


@pytest.fixture(autouse=True)
def accounts(monkeypatch: pytest.MonkeyPatch) -> Calls:
  return replace(monkeypatch, checklist, "list_reconciliation_accounts", returns=[])


def account(**overrides: Any) -> Row:
  return {"kind": "manual", "account_number": "2350", "status": {"state": "open"}, "superseded_by": None, "signed_off_through": None, **overrides}


def by_key(built: BokslutChecklist | None) -> dict[str, ChecklistItem]:
  assert built is not None
  return {item["key"]: item for item in built["items"]}


def test_the_catalogue_has_unique_keys_that_satisfy_the_table_check_in_work_order() -> None:
  keys = [item["key"] for item in BOKSLUT_CHECKLIST]
  assert len(set(keys)) == len(keys)
  assert all(re.fullmatch(r"[a-z0-9_]{1,64}", key) for key in keys)
  assert (keys[0], keys[-1]) == ("bank_signed", "annual_accounts_reviewed")


class TestComputeAutoStates:
  def test_judges_sign_offs_through_the_balansdag_tie_outs_and_readiness_counts(self) -> None:
    rows = [
      account(kind="bank", account_number="1930", signed_off_through="2026-12-31"),
      account(kind="bank", account_number="1931", signed_off_through="2026-11-30", superseded_by="bank:1"),
      account(kind="skattekonto", account_number="1630"),
      account(account_number="1510", status={"state": "reconciled"}),
      account(signed_off_through="2026-12-31"),
      account(account_number="2990", signed_off_through="2026-06-30"),
    ]
    assert compute_auto_states(rows, ChecklistReadiness(2, 0, True), "2026-12-31") == {
      "bank_signed": "done",
      "skattekonto_signed": "open",
      "ar_reconciled": "done",
      "ap_reconciled": "not_applicable",
      "balance_accounts_signed": "open",
      "no_drafts": "open",
      "voucher_gaps_explained": "done",
      "trial_balance_balanced": "done",
    }

  def test_marks_feeds_the_company_does_not_have_as_not_applicable_and_leaves_unknown_inputs_out(self) -> None:
    states = compute_auto_states([], None, "2026-12-31")
    assert states["bank_signed"] == states["skattekonto_signed"] == "not_applicable"
    assert "no_drafts" not in states
    assert compute_auto_states(None, None, "2026-12-31") == {}


def test_a_stored_row_overrides_the_computed_state_and_counts_in_the_summary() -> None:
  signed = {"note": "Inget skattekonto kopplat", "done_by": "user-1", "done_at": "2027-01-05T08:00:00Z"}
  rows = [
    {"item_key": "skattekonto_signed", "state": "not_applicable", **signed},
    {"item_key": "inventory_valued", "state": "done", "note": None, "done_by": "user-1", "done_at": "2027-01-06T08:00:00Z"},
  ]
  built = assemble_checklist(PERIOD, {"skattekonto_signed": "open", "no_drafts": "done"}, rows)
  items = by_key(built)
  overridden = {"auto_state": "open", "stored_state": "not_applicable", "effective_state": "not_applicable", **signed}
  assert items["skattekonto_signed"].items() >= overridden.items()
  manual = items["inventory_valued"]
  assert (manual["auto_state"], manual["effective_state"], manual["done_at"]) == (None, "done", "2027-01-06T08:00:00Z")
  assert (items["no_drafts"]["auto_state"], items["no_drafts"]["stored_state"], items["no_drafts"]["effective_state"]) == ("done", None, "done")
  assert items["accruals_posted"]["effective_state"] == "open"
  assert built["summary"] == {"total": len(BOKSLUT_CHECKLIST), "done": 2, "not_applicable": 1, "open": len(BOKSLUT_CHECKLIST) - 3}


class TestK3Steps:
  def test_rules_the_k3_only_steps_out_of_a_k2_year_and_leaves_them_open_in_a_k3_year(self) -> None:
    k2 = compute_auto_states(None, None, "2026-12-31", "k2")
    assert all(k2[key] == "not_applicable" for key in K3_ONLY)
    assert "impairment_indications" not in k2
    assert not compute_auto_states(None, None, "2026-12-31", "k3").keys() & set(K3_ONLY)
    items = by_key(assemble_checklist(PERIOD, k2, []))
    assert (items["deferred_tax"]["auto_state"], items["deferred_tax"]["effective_state"]) == ("not_applicable", "not_applicable")
    assert (items["impairment_indications"]["auto_state"], items["impairment_indications"]["effective_state"]) == (None, "open")

  # The company column holds the LATEST year's framework: a K2 year still open while the next year is elected K3 keeps its
  # K2 checklist.
  @pytest.mark.parametrize(("year", "company", "state"), [("k3", "k2", "open"), ("k2", "k3", "not_applicable")])
  @pytest.mark.asyncio
  async def test_reads_the_years_own_framework_not_the_companys(self, session: AsyncSession, year: str, company: str, state: str) -> None:
    seed = await seed_company(session)
    await session.execute(text("UPDATE companies SET accounting_framework = :f WHERE id = :c"), {"f": company, "c": seed.company_id})
    await session.execute(
      text("""
        INSERT INTO fiscal_period_frameworks (company_id, fiscal_period_id, framework, source) VALUES (:c, :p, :f, 'company_default')
        ON CONFLICT (fiscal_period_id) DO UPDATE SET framework = excluded.framework, source = excluded.source
      """),
      {"c": seed.company_id, "p": seed.fiscal_period_id, "f": year},
    )
    items = by_key(await build_bokslut_checklist(session, seed.company_id, seed.user_id, str(seed.fiscal_period_id), readiness=None))
    assert items["component_review"]["effective_state"] == items["deferred_tax"]["effective_state"] == state


@pytest.mark.asyncio
class TestBuildBokslutChecklist:
  async def test_reads_the_period_and_rows_computes_readiness_when_not_given_and_survives_a_failed_reconciliation_read(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    seed = await seed_company(session)
    period_id = str(seed.fiscal_period_id)
    await set_checklist_item(session, seed.company_id, seed.user_id, period_id, {"item_key": "inventory_valued", "state": "done"})

    calls: list[Row] = []

    async def refused(session: AsyncSession, company_id: UUID, **window: str) -> None:
      calls.append(window)
      await session.execute(text("SELECT * FROM no_such_table"))

    monkeypatch.setattr(checklist, "list_reconciliation_accounts", refused)
    gaps = [{"series": "A", "from": 12, "to": 12}]
    readiness = replace(
      monkeypatch, year_end_service, "validate_year_end_readiness", returns={"draftCount": 0, "unexplainedGaps": gaps, "trialBalanceBalanced": True}
    )

    built = await build_bokslut_checklist(session, seed.company_id, seed.user_id, period_id)
    items = by_key(built)
    assert built is not None
    assert built["period"]["id"] == period_id
    assert items["inventory_valued"]["effective_state"] == "done"
    assert (items["no_drafts"]["effective_state"], items["voucher_gaps_explained"]["effective_state"]) == ("done", "open")
    assert (items["bank_signed"]["auto_state"], items["bank_signed"]["effective_state"]) == (None, "open")
    # The database's refusal of the one read costs the others nothing: the year is known to be K2.
    assert items["deferred_tax"]["auto_state"] == "not_applicable"
    assert calls == [{"today": "2026-12-31", "window_from": "2026-01-01", "window_to": "2026-12-31"}]
    assert readiness.args[0][1:] == (seed.company_id, seed.user_id, period_id)

  async def test_links_the_inventory_step_to_the_stock_count_page_only_where_the_stock_count_is_on(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    seed = await seed_company(session)

    async def href() -> str | None:
      built = await build_bokslut_checklist(session, seed.company_id, seed.user_id, str(seed.fiscal_period_id), readiness=None)
      return by_key(built)["inventory_valued"].get("href")

    monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", "")
    assert await href() is None
    monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", str(seed.company_id))
    assert await href() == STOCK_COUNT_HREF == "/bookkeeping/year-end/inventering"
    monkeypatch.setattr(settings, "BOLAGET_COMPANY_IDS", "")
    assert await href() is None

  async def test_skips_the_readiness_computation_when_told_to_and_returns_none_for_a_foreign_period(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, accounts: Calls
  ) -> None:
    seed, other = await seed_company(session), await seed_company(session)
    readiness = replace(monkeypatch, year_end_service, "validate_year_end_readiness")
    assert await build_bokslut_checklist(session, seed.company_id, seed.user_id, str(seed.fiscal_period_id), readiness=None)
    assert readiness.args == []
    for foreign in (other.fiscal_period_id, uuid4()):
      assert await build_bokslut_checklist(session, seed.company_id, seed.user_id, str(foreign)) is None

  async def test_takes_the_callers_own_reconciliation_list(self, session: AsyncSession, accounts: Calls) -> None:
    seed = await seed_company(session)

    async def held() -> list[Row]:
      return [account(kind="bank", signed_off_through="2026-12-31")]

    built = await build_bokslut_checklist(session, seed.company_id, seed.user_id, str(seed.fiscal_period_id), readiness=None, accounts=held())
    assert by_key(built)["bank_signed"]["auto_state"] == "done"
    assert accounts.args == []


@pytest.mark.asyncio
class TestSetChecklistItem:
  async def test_upserts_as_the_acting_user_with_the_done_stamp_and_refuses_unknown_items_or_bad_states(self, session: AsyncSession) -> None:
    seed = await seed_company(session)

    async def put(item_key: str, state: str, note: str | None = None) -> Row:
      return await set_checklist_item(session, seed.company_id, seed.user_id, str(seed.fiscal_period_id), {"item_key": item_key, "state": state, "note": note})

    done = await put("inventory_valued", "done", " Inventerat 2026-12-30 ")
    assert (done["state"], done["note"], done["done_by"], done["updated_by"]) == ("done", "Inventerat 2026-12-30", str(seed.user_id), str(seed.user_id))
    assert done["done_at"] == done["updated_at"] is not None

    reopened = await put("inventory_valued", "open")
    assert (reopened["state"], reopened["note"], reopened["done_by"], reopened["done_at"]) == ("open", None, None, None)
    count = await session.scalar(text("SELECT count(*) FROM bokslut_checklist_items WHERE company_id = :c"), {"c": seed.company_id})
    assert count == 1

    for item_key, state, note, code in (
      ("nope", "done", None, "UNKNOWN_ITEM"),
      ("no_drafts", "maybe", None, "INVALID_STATE"),
      ("no_drafts", "done", "x" * 2001, "NOTE_TOO_LONG"),
    ):
      with pytest.raises(BokslutChecklistError) as refused:
        await put(item_key, state, note)
      assert refused.value.code == code

  async def test_refuses_a_viewer_and_a_member_signing_as_someone_else(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    viewer, member = await insert_user(session), await insert_user(session)
    await insert_company_member(session, seed.company_id, viewer, "viewer")
    await insert_company_member(session, seed.company_id, member, "member")
    tick = {"item_key": "accruals_posted", "state": "done"}
    period_id = str(seed.fiscal_period_id)
    for acting, signing in ((viewer, viewer), (member, seed.user_id)):
      async with as_user(session, acting, seed.company_id):
        with pytest.raises(RpcError, match="row-level security"):
          await set_checklist_item(session, seed.company_id, signing, period_id, tick)
    async with as_user(session, member, seed.company_id):
      assert (await set_checklist_item(session, seed.company_id, member, period_id, tick))["done_by"] == str(member)
