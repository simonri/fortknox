"""post_kontantmetod_cutoff on a real kontantmetoden company. Port of src/lib/pending-operations/__tests__/kontantmetod-cutoff-executor.test.ts;
what the cut-off itself books is tested with api.bookkeeping.kontantmetod_cutoff."""

from datetime import date
from typing import Any

import pytest
import pytest_asyncio
from api.agent.pending.commit import vouchers
from api.bookkeeping import kontantmetod_cutoff as cutoff
from api.tests.agent.commit_world import CommitWorld
from api.tests.agent.conftest import Calls

pytestmark = pytest.mark.asyncio

MISSING = "00000000-0000-4000-8000-000000000000"
COVERED: dict[str, Any] = {"acknowledged_filed_vat_periods": [], "acknowledged_legacy_invoice_ids": []}


@pytest_asyncio.fixture(autouse=True)
async def books(world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
  """One supplier invoice of 2026 unpaid at the year end, seen from after it."""
  await world.settings(accounting_method="cash", entity_type="aktiebolag")
  await world.chart("1930", "2440", "2441", "2641", "2648", "5410", "1510", "1513", "2618", "3001")
  await world.supplier_invoice(status="approved", remaining_amount=1250, invoice_date=date(2026, 12, 10), due_date=date(2027, 1, 10))
  monkeypatch.setattr(vouchers, "today_iso_stockholm", lambda: "2027-01-15")


async def staged(world: CommitWorld, **params: Any) -> dict[str, Any]:
  """What the staging tool stores: the year's facts and the preview's fingerprint."""
  period = await world.row("fiscal_periods", world.tenant.fiscal_period_id)
  period = {"id": str(period["id"]), "period_start": str(period["period_start"]), "period_end": str(period["period_end"])}
  assessment = await cutoff.assess_kontantmetod_cutoff(world.session, world.company, period, None, "aktiebolag", acknowledged_legacy_invoice_ids=[])
  previewed = await cutoff.preview_paid_before_posting_corrections(world.session, world.company, assessment.collection.paid_before_posting, assessment.plans)
  fingerprint = cutoff.cutoff_preview_fingerprint(
    collection=assessment.collection,
    lines=assessment.lines,
    entity_type="aktiebolag",
    period_end=period["period_end"],
    plans=assessment.plans,
    corrections=previewed.corrections,
    correction_refusals=previewed.refusals,
    **COVERED,
  )
  shown = {"fiscal_period_id": period["id"], "period_end": period["period_end"], "entity_type": "aktiebolag", "preview_fingerprint": fingerprint}
  return {**shown, **params}


async def test_posts_what_was_previewed_once(world: CommitWorld) -> None:
  params = await staged(world)
  data = await world.done("post_kontantmetod_cutoff", params)
  assert await world.count("journal_entries", "status = 'posted'") == 1
  assert data
  again = await world.approve("post_kontantmetod_cutoff", params)
  assert (again.refusal, "redan bokförd" in again.result["error"]) == ((409, None, "rejected"), True)


async def test_a_reskontra_changed_since_the_preview_posts_nothing(world: CommitWorld) -> None:
  params = await staged(world)
  await world.supplier_invoice(status="approved", remaining_amount=500, total=500, supplier_invoice_number="LF-2", invoice_date=date(2026, 12, 11))
  approved = await world.approve("post_kontantmetod_cutoff", params)
  assert approved.refusal == (409, None, "rejected")
  assert "Reskontran har ändrats" in approved.result["error"]
  acknowledged = await world.approve("post_kontantmetod_cutoff", await staged(world, acknowledge_filed_vat_periods=["2026-12"]))
  assert acknowledged.refusal == (409, None, "rejected")
  assert await world.count("journal_entries") == 0


@pytest.mark.parametrize("missing", ["fiscal_period_id", "period_end", "entity_type", "preview_fingerprint"])
async def test_refuses_malformed_params(world: CommitWorld, missing: str) -> None:
  params = {name: value for name, value in (await staged(world)).items() if name != missing}
  assert (await world.approve("post_kontantmetod_cutoff", params)).refusal == (400, None, "rejected")


async def test_refuses_acknowledgements_that_are_no_list_of_texts(world: CommitWorld) -> None:
  for name in ("acknowledge_filed_vat_periods", "acknowledge_legacy_invoice_ids"):
    assert (await world.approve("post_kontantmetod_cutoff", await staged(world, **{name: [1]}))).refusal == (400, None, "rejected")


async def test_refuses_what_changed_in_the_year_or_the_company(world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
  params = await staged(world)
  assert (await world.approve("post_kontantmetod_cutoff", {**params, "fiscal_period_id": MISSING})).refusal == (404, None, "rejected")
  for changed in ({"period_end": "2026-11-30"}, {"entity_type": "enskild_firma"}):
    assert (await world.approve("post_kontantmetod_cutoff", {**params, **changed})).refusal == (409, None, "rejected")
  monkeypatch.setattr(vouchers, "today_iso_stockholm", lambda: "2026-12-31")
  early = await world.approve("post_kontantmetod_cutoff", params)
  assert (early.refusal, "först efter periodens slut" in early.result["error"]) == ((409, None, "rejected"), True)
  monkeypatch.setattr(vouchers, "today_iso_stockholm", lambda: "2027-01-15")
  await world.settings(accounting_method="accrual")
  assert (await world.approve("post_kontantmetod_cutoff", params)).result["error"] == "Företaget använder inte kontantmetoden"
  await world.settings(accounting_method="cash")
  await world.lock()
  assert (await world.approve("post_kontantmetod_cutoff", params)).result["error"] == "Räkenskapsperioden är stängd eller låst"


async def test_a_lock_date_past_the_year_end_answers_its_code(world: CommitWorld) -> None:
  params = await staged(world)
  await world.settings(bookkeeping_locked_through=date(2026, 12, 31))
  approved = await world.approve("post_kontantmetod_cutoff", params)
  assert approved.refusal == (409, "KONTANTMETOD_CUTOFF_PERIOD_LOCKED", "rejected")
  assert await world.count("journal_entries") == 0


async def test_what_posted_before_it_stopped_is_named(world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
  posted = {"journal_entry_id_1": "je-1"}
  params = await staged(world)
  monkeypatch.setattr(cutoff, "post_kontantmetod_cutoff", Calls(cutoff.KontantmetodCutoffPartialError("avbröts", posted, ValueError("nej"))))
  approved = await world.approve("post_kontantmetod_cutoff", params)
  assert (approved.row["status"], approved.row["result_data"]["posted_ids"]) == ("failed_partial", posted)
