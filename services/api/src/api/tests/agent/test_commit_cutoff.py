"""post_kontantmetod_cutoff on a real kontantmetoden company. Port of src/lib/pending-operations/__tests__/kontantmetod-cutoff-executor.test.ts;
what the cut-off itself books is tested with api.bookkeeping.kontantmetod_cutoff."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, ClassVar

import pytest
import pytest_asyncio
from api.agent.pending.commit import vouchers
from api.bookkeeping import kontantmetod_cutoff as cutoff
from api.bookkeeping.service import TargetPeriodLockedError
from api.tests.agent.commit_world import CommitWorld
from api.tests.agent.conftest import Calls
from api.tests.agent.rows import insert_row
from api.tests.fixtures.pg import insert_fiscal_period

pytestmark = pytest.mark.asyncio

MISSING = "00000000-0000-4000-8000-000000000000"


@pytest_asyncio.fixture(autouse=True)
async def books(world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
  """One supplier invoice of 2026 unpaid at the year end, seen from after it."""
  await world.settings(accounting_method="cash", entity_type="aktiebolag")
  await world.chart("1930", "2440", "2441", "2641", "2648", "5410", "1510", "1513", "2611", "2618", "3001")
  await world.supplier_invoice(status="approved", remaining_amount=1250, invoice_date=date(2026, 12, 10), due_date=date(2027, 1, 10))
  monkeypatch.setattr(vouchers, "today_iso_stockholm", lambda: "2027-01-15")


async def staged(world: CommitWorld, *, acknowledged: list[str] | None = None, carries: Any = None, **params: Any) -> dict[str, Any]:
  """What the staging tool stores: the year's facts, the acknowledgements and the preview's fingerprint. `carries` are the manual carries the
  approver saw, when the stored ones are others."""
  period = await world.row("fiscal_periods", world.tenant.fiscal_period_id)
  period = {"id": str(period["id"]), "period_start": str(period["period_start"]), "period_end": str(period["period_end"])}
  legacy, filed = params.get("acknowledge_legacy_invoice_ids") or [], acknowledged or []
  assessment = await cutoff.assess_kontantmetod_cutoff(world.session, world.company, period, None, "aktiebolag", acknowledged_legacy_invoice_ids=legacy)
  plans = [*assessment.plans, *cutoff.resolve_kontantmetod_manual_carries(assessment.collection, carries or params.get("manual_carries"))]
  previewed = await cutoff.preview_paid_before_posting_corrections(world.session, world.company, assessment.collection.paid_before_posting, assessment.plans)
  fingerprint = cutoff.cutoff_preview_fingerprint(
    collection=assessment.collection,
    lines=assessment.lines,
    entity_type="aktiebolag",
    period_end=period["period_end"],
    plans=plans,
    corrections=previewed.corrections,
    correction_refusals=previewed.refusals,
    acknowledged_filed_vat_periods=filed,
    acknowledged_legacy_invoice_ids=legacy,
  )
  shown = {"fiscal_period_id": period["id"], "period_end": period["period_end"], "entity_type": "aktiebolag", "preview_fingerprint": fingerprint}
  return {**shown, **({"acknowledge_filed_vat_periods": filed} if filed else {}), **params}


async def paid_in_january(world: CommitWorld) -> tuple[str, str]:
  """A customer invoice of December, paid 2027-01-14 by a verifikat that booked its revenue and moms: (invoice, verifikat)."""
  year = await insert_fiscal_period(
    world.session, world.tenant.user_id, world.company, period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), name="2027"
  )
  invoice = await world.invoice(invoice_number="F-2", status="paid", paid_amount=1250, remaining_amount=0, invoice_date=date(2026, 12, 5))
  generated = {"source_type": "invoice_cash_payment", "source_id": invoice, "fiscal_period_id": str(year), "day": "2027-01-14"}
  entry = await world.voucher(("1930", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250), **generated)
  payment = {"payment_date": date(2027, 1, 14), "amount": 1250, "currency": "SEK", "journal_entry_id": entry}
  await insert_row(world.session, "invoice_payments", company_id=world.company, user_id=world.tenant.user_id, invoice_id=invoice, **payment)
  return invoice, entry


async def filed_declaration(world: CommitWorld, tax_period: str, due: date, filed: datetime) -> None:
  own = {"company_id": world.company, "user_id": world.tenant.user_id, "title": "Momsdeklaration", "tax_deadline_type": "moms_quarterly"}
  done = {"tax_period": tax_period, "due_date": due, "status": "submitted", "is_completed": True, "completed_at": filed}
  await insert_row(world.session, "deadlines", deadline_type="tax", **own, **done)


async def legacy_cutoff(world: CommitWorld, period: Any, day: str) -> None:
  """An aggregate cut-off of the receivables as Accounted booked it before the per-invoice one."""
  entry = await world.voucher(("1510", 1250, 0), ("3001", 0, 1000), ("2618", 0, 250), day=day, fiscal_period_id=str(period), source_type="year_end")
  await insert_row(world.session, "kontantmetod_cutoff_entries", company_id=world.company, kind="receivable", fiscal_period_id=period, journal_entry_id=entry)


CUTOFF = "post_kontantmetod_cutoff"
DRIFTED, MANUALLY = "Reskontran har ändrats", "måste hanteras manuellt"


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
  params = await staged(world)
  for name in ("acknowledge_filed_vat_periods", "acknowledge_legacy_invoice_ids"):
    for malformed in ([1], "2026-Q4"):
      assert (await world.approve("post_kontantmetod_cutoff", {**params, name: malformed})).refusal == (400, None, "rejected")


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


async def test_corrects_a_payment_booked_before_the_cut_off(world: CommitWorld) -> None:
  invoice, entry = await paid_in_january(world)
  data = await world.done(CUTOFF, await staged(world))
  assert sorted(carry["side"] for carry in data["posted"]) == ["customer", "supplier"]
  (corrected,) = data["corrected"]
  assert (corrected["invoice_id"], corrected["cash_entry_id"], data["correction_failed"], data["manual_corrections"]) == (invoice, entry, [], [])
  assert (await world.row("journal_entries", entry))["status"] == "reversed"
  # The payment now clears the receivable: the revenue and the moms are the closed year's.
  assert await world.lines(corrected["correction_entry_id"]) == {"1510": -1250, "1930": 1250}


async def test_a_locked_correction_date_posts_nothing(world: CommitWorld) -> None:
  await paid_in_january(world)
  params = await staged(world)
  await world.execute("UPDATE fiscal_periods SET locked_at = now() WHERE company_id = :c AND name = '2027'", c=world.company)
  before = await world.count("journal_entries")
  approved = await world.approve(CUTOFF, params)
  assert approved.refusal == (409, "KONTANTMETOD_CUTOFF_PERIOD_LOCKED", "rejected")
  assert "2027-01-14" in approved.result["error"]
  assert await world.count("journal_entries") == before


async def test_a_filed_vat_period_is_refused_until_it_is_acknowledged(world: CommitWorld) -> None:
  await filed_declaration(world, "2026-Q4", date(2027, 2, 12), datetime(2027, 2, 12, 10, tzinfo=UTC))
  refused = await world.approve(CUTOFF, await staged(world))
  assert refused.refusal == (409, "KONTANTMETOD_CUTOFF_VAT_PERIOD_FILED", "rejected")
  assert await world.count("journal_entries") == 0
  data = await world.done(CUTOFF, await staged(world, acknowledged=["2026-Q4"]))
  assert data["amended_vat_periods_required"] == [{"tax_period": "2026-Q4", "period_start": "2026-10-01", "period_end": "2026-12-31", "filed_on": "2027-02-12"}]
  assert len(data["posted"]) == 1


async def test_acknowledged_legacy_covered_invoices_are_carried(world: CommitWorld) -> None:
  year = await insert_fiscal_period(
    world.session, world.tenant.user_id, world.company, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025"
  )
  old = await world.invoice(invoice_number="F-OLD", invoice_date=date(2025, 11, 1))
  await legacy_cutoff(world, year, "2025-12-31")
  # Withheld, the invoice stays out of what is posted; acknowledged, it is carried.
  params = await staged(world, acknowledge_legacy_invoice_ids=[old])
  assert DRIFTED in (await world.approve(CUTOFF, {**params, "acknowledge_legacy_invoice_ids": []})).result["error"]
  data = await world.done(CUTOFF, params)
  assert old in [carry["invoice_id"] for carry in data["posted"]]


async def test_nothing_is_posted_in_a_legacy_period(world: CommitWorld) -> None:
  await legacy_cutoff(world, world.tenant.fiscal_period_id, "2026-12-31")
  approved = await world.approve(CUTOFF, await staged(world))
  assert (approved.refusal, "äldre bokslutsavgränsning" in approved.result["error"]) == ((409, None, "rejected"), True)
  assert await world.count("journal_entries") == 1


async def test_a_failed_correction_is_reported_and_fails_nothing(world: CommitWorld, monkeypatch: pytest.MonkeyPatch) -> None:
  invoice, entry = await paid_in_january(world)
  params = await staged(world)
  monkeypatch.setattr(cutoff.posting_port, "correct_journal_entry", Calls(TargetPeriodLockedError("2027-01-14", "2027")))
  data = await world.done(CUTOFF, params)
  assert (len(data["posted"]), data["corrected"]) == (2, [])
  (failed,) = data["correction_failed"]
  assert (failed["invoice_id"], failed["reference"], failed["cash_entry_id"]) == (invoice, "F-2", entry)
  assert failed["code"] == "TARGET_PERIOD_LOCKED"
  assert failed["message"]
  assert (await world.row("journal_entries", entry))["status"] == "posted"


class TestManualCarries:
  """A ROT invoice partly paid in the year: 4 000 of the customer's 8 750, so 4 750 is open, and 2 035,71 of Skatteverkets 3 750."""

  LINES: ClassVar[list[dict[str, Any]]] = [
    {"account_number": "1510", "debit_amount": 4750, "credit_amount": 0},
    {"account_number": "1513", "debit_amount": 2035.71, "credit_amount": 0},
    {"account_number": "3001", "debit_amount": 0, "credit_amount": 5428.57},
    {"account_number": "2611", "debit_amount": 0, "credit_amount": 1357.14},
  ]

  @pytest_asyncio.fixture
  async def invoice(self, world: CommitWorld) -> str:
    part = {"deduction_total": 3750, "status": "partially_paid", "paid_amount": 4000, "remaining_amount": 4750}
    invoice = await world.invoice(12500, invoice_number="F-ROT", invoice_date=date(2026, 11, 15), **part)
    payment = {"invoice_id": invoice, "payment_date": date(2026, 12, 1), "amount": 4000, "currency": "SEK"}
    await insert_row(world.session, "invoice_payments", company_id=world.company, user_id=world.tenant.user_id, **payment)
    return invoice

  def carry(self, invoice: str, lines: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    return [{"invoice_id": invoice, "lines": lines or self.LINES}]

  async def test_posts_with_the_rule_built_ones(self, world: CommitWorld, invoice: str) -> None:
    data = await world.done(CUTOFF, await staged(world, manual_carries=self.carry(invoice)))
    entries = {carry["side"]: carry for carry in data["posted"]}
    assert (sorted(entries), entries["customer"]["invoice_id"], entries["customer"]["reference"]) == (["customer", "supplier"], invoice, "F-ROT")
    posted = entries["customer"]["journal_entry_id"]
    assert await world.lines(posted) == {"1510": 4750, "1513": Decimal("2035.71"), "2611": Decimal("-1357.14"), "3001": Decimal("-5428.57")}
    assert str((await world.row("invoices", invoice))["journal_entry_id"]) == posted

  async def test_lines_that_are_not_what_was_approved_post_nothing(self, world: CommitWorld, invoice: str) -> None:
    seen = [*self.LINES[:2], {**self.LINES[2], "credit_amount": 5428.56}, {**self.LINES[3], "credit_amount": 1357.15}]
    approved = await world.approve(CUTOFF, await staged(world, manual_carries=self.carry(invoice), carries=self.carry(invoice, seen)))
    assert (approved.refusal, DRIFTED in approved.result["error"]) == ((409, None, "rejected"), True)
    assert await world.count("journal_entries") == 0

  async def test_refuses_a_1513_that_is_not_exactly_the_open_share(self, world: CommitWorld, invoice: str) -> None:
    short = [
      self.LINES[0],
      {"account_number": "1513", "debit_amount": 1000, "credit_amount": 0},
      {"account_number": "3001", "debit_amount": 0, "credit_amount": 4600},
      {"account_number": "2611", "debit_amount": 0, "credit_amount": 1150},
    ]
    params = await staged(world)
    approved = await world.approve(CUTOFF, {**params, "manual_carries": self.carry(invoice, short)})
    assert approved.refusal == (409, "KONTANTMETOD_MANUAL_CARRY_DEDUCTION_MISMATCH", "rejected")
    assert await world.count("journal_entries") == 0

  async def test_refuses_an_invoice_no_longer_waiting_for_one(self, world: CommitWorld, invoice: str) -> None:
    params = await staged(world, manual_carries=self.carry(invoice))
    await world.execute("UPDATE invoices SET status = 'paid', paid_amount = 8750, remaining_amount = 0 WHERE id = :id", id=invoice)
    rest = {"invoice_id": invoice, "payment_date": date(2026, 12, 20), "amount": 4750, "currency": "SEK"}
    await insert_row(world.session, "invoice_payments", company_id=world.company, user_id=world.tenant.user_id, **rest)
    approved = await world.approve(CUTOFF, params)
    assert approved.refusal == (409, "KONTANTMETOD_MANUAL_CARRY_INVALID", "rejected")
    assert await world.count("journal_entries") == 0

  async def test_only_manual_items_left_are_named_as_such(self, world: CommitWorld, invoice: str) -> None:
    await world.done(CUTOFF, await staged(world))
    approved = await world.approve(CUTOFF, await staged(world))
    assert (approved.refusal, MANUALLY in approved.result["error"]) == ((409, None, "rejected"), True)
    assert await world.count("journal_entries") == 1
