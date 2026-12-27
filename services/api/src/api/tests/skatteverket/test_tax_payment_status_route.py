"""Port of src/app/api/skatteverket/tax-payments/[period]/__tests__/route.test.ts (29 cases, the it.each rows counted once) against the real
route, payment orders and salary runs. As there, the day's declared sum (resolveSkattekontoDueDate) is faked, and one case of ours runs the
real one."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.models.user import User
from api.skatteverket import tax_payments
from api.tests.banking.ingest_world import failing_statement
from api.tests.banking.payment_order_seed import insert_signing
from api.tests.banking.payment_prepare_world import SkattekontoWorld, install_skattekonto_owners
from api.tests.salary.conftest import anonymous, insert_row, insert_run
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TOTALS = {"total_tax": 12000, "total_avgifter": 12568}
FRESH = {**TOTALS, "tax_payment_file_generated_at": None, "tax_payment_file_format": None, "tax_paid_at": None}
FRIDAY, MONDAY = "2026-12-11", "2026-12-14"


def at(value: str) -> datetime:
  return datetime.fromisoformat(value)


class Panel:
  def __init__(self, client: httpx.AsyncClient, world: SkattekontoWorld, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.client, self.world, self.user, self.monkeypatch = client, world, user, monkeypatch
    self.session, self.company = world.session, world.company
    self.day_calls: list[tuple[Any, ...]] = []

  def clock(self, now: str) -> None:
    self.monkeypatch.setattr(tax_payments, "_now", lambda: at(now).astimezone(UTC))
    self.monkeypatch.setattr(tax_payments, "today_iso_stockholm", lambda: now[:10])

  def due_day(self, answer: Any) -> None:
    async def resolve(_session: Any, *args: Any) -> Any:
      self.day_calls.append(args)
      if isinstance(answer, Exception):
        raise answer
      return answer

    self.monkeypatch.setattr(tax_payments, "resolve_skattekonto_due_date", resolve)

  async def agi(self, month: int, status: str = "submitted", **columns: Any) -> UUID:
    owner = {"company_id": self.company, "user_id": self.user.id, "period_year": 2026, "period_month": month}
    return await insert_row(self.session, "agi_declarations", {**owner, "xml_content": "<x/>", "individuppgifter": "[]", "status": status, **TOTALS, **columns})

  async def order(self, status: str = "accepted", amount: str = "24568.00", day: str = FRIDAY, signing: dict[str, Any] | None = None) -> UUID:
    """An order to the skattekonto in a signing (whose columns are `signing`), at the bank when its status says so."""
    batch = await insert_signing(self.session, self.company, self.user.id, "created")
    if signing:
      await self.world.change("payment_order_batches", batch, signing)
    return await self.world.tax_order(status, amount, day, batch_id=batch)

  async def get(self, period: str) -> httpx.Response:
    return await self.client.get(f"/skatteverket/tax-payments/{period}")

  async def data(self, period: str) -> dict[str, Any]:
    res = await self.get(period)
    assert res.status_code == 200, res.text
    return res.json()["data"]

  async def bank_payment(self, period: str = "2026-11") -> dict[str, Any] | None:
    return (await self.data(period))["bank_payment"]


@pytest_asyncio.fixture
async def panel(client: httpx.AsyncClient, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> Panel:
  company = await make_company(session, user)
  world = await SkattekontoWorld.build(session, company, user, monkeypatch)
  await world.settings(vat_registered=True, vat_taxable_base_over_40m=False)
  return Panel(client, world, user, monkeypatch)


class TestStatus:
  async def test_401_when_not_authenticated(self, app: FastAPI, panel: Panel) -> None:
    assert (await anonymous(app, "GET", "/skatteverket/tax-payments/2026-09")).status_code == 401

  async def test_400_for_an_invalid_period(self, panel: Panel) -> None:
    res = await panel.get("2026-9")
    assert (res.status_code, res.json()) == (400, {"error": "Ogiltig period. Använd YYYY-MM."})

  async def test_answers_null_when_the_period_has_no_declaration(self, panel: Panel) -> None:
    await panel.agi(8)
    other = await make_company(panel.session, panel.user, active=False)
    await insert_row(
      panel.session,
      "agi_declarations",
      {"company_id": other, "user_id": panel.user.id, "period_year": 2026, "period_month": 9, "xml_content": "<x/>", "individuppgifter": "[]"},
    )
    res = await panel.get("2026-09")
    assert (res.status_code, res.json()) == (200, {"data": None})

  async def test_carries_the_periods_real_payment_due_date_not_a_hard_coded_12th(self, panel: Panel) -> None:
    await panel.agi(8)
    # 12 September 2026 is a Saturday: the money is due on the Monday (issue #69).
    assert await panel.data("2026-08") == {**FRESH, "payment_due_date": "2026-09-14", "period_conflict": None, "bank_payment": None}

  @pytest.mark.parametrize(("over_40m", "due"), [(False, "2026-08-17"), (True, "2026-08-12")])
  async def test_august_is_due_the_17th_up_to_the_sek_40m_base_and_the_12th_above_it(self, panel: Panel, over_40m: bool, due: str) -> None:
    await panel.world.settings(vat_taxable_base_over_40m=over_40m)
    await panel.agi(7)
    assert (await panel.data("2026-07"))["payment_due_date"] == due

  async def test_carries_the_file_stamp(self, panel: Panel) -> None:
    await panel.agi(8, tax_payment_file_generated_at=at("2026-09-01T10:00:00+00:00"), tax_payment_file_format="pain001")
    data = await panel.data("2026-08")
    assert (data["tax_payment_file_generated_at"], data["tax_payment_file_format"]) == ("2026-09-01T10:00:00+00:00", "pain001")

  async def test_reads_a_small_company_when_the_settings_cannot_be_read(self, panel: Panel) -> None:
    await panel.world.settings(vat_taxable_base_over_40m=True)
    await panel.agi(7)
    async with failing_statement(panel.session, "vat_taxable_base_over_40m"):
      assert (await panel.data("2026-07"))["payment_due_date"] == "2026-08-17"


# Everything declared due on Monday 14 December: the quarter's moms and the November AGI.
MOMS = {"source": "vat_declaration", "period": "2026-Q3", "amount": Decimal(60000)}
AGI_PART = {"source": "agi", "period": "2026-11", "amount": Decimal(24568)}


def due_day(*components: dict[str, Any], total: int = 84568) -> dict[str, Any]:
  return {"ok": True, "combined": {"due_date": MONDAY, "total": Decimal(total), "components": list(components), "excluded": []}, "parts": []}


DUE_DAY = due_day(MOMS, AGI_PART)


def shown(status: str, *, amount: int = 24568, day: str = FRIDAY, signed: bool = True, pays: bool = True) -> dict[str, Any]:
  return {"status": status, "amount": amount, "requested_execution_date": day, "signed": signed, "pays_declaration": pays}


class TestABankPaymentOnTheDayThePeriodIsPaidOn:
  @pytest_asyncio.fixture(autouse=True)
  async def _november(self, panel: Panel) -> None:
    """The November AGI the evening it was filed and paid: due Saturday 12 December, so Monday the 14th, and paid the Friday before."""
    panel.clock("2026-11-24T21:10:00+01:00")
    await panel.agi(11)
    panel.due_day(AssertionError("the due day is not read"))

  async def test_carries_a_payment_already_signed_for_that_day(self, panel: Panel) -> None:
    await panel.order()
    data = await panel.data("2026-11")
    assert data["payment_due_date"] == MONDAY
    assert data["bank_payment"] == shown("accepted")
    # A payment of exactly the declaration asks nothing more.
    assert panel.day_calls == []

  @pytest.mark.parametrize("day", ["2026-12-10", "2026-12-15"])
  async def test_reads_no_payment_outside_the_days_towards_the_due_date(self, panel: Panel, day: str) -> None:
    await panel.order(day=day)
    assert await panel.bank_payment() is None

  @pytest.mark.parametrize("status", ["cancelled", "failed", "rejected"])
  async def test_never_reads_an_order_that_pays_nothing(self, panel: Panel, status: str) -> None:
    order = await panel.order()
    await panel.world.change("payment_orders", order, {"status": status})
    assert await panel.bank_payment() is None

  async def test_shows_a_larger_payment_of_the_day_without_reading_it_as_this_declarations(self, panel: Panel) -> None:
    # The momsdeklaration due the same day, paid on its own: 60 000 kr. Signed all the same: the panel keeps its status word (Planerad).
    panel.due_day(DUE_DAY)
    await panel.order(amount="60000.00")
    assert await panel.bank_payment() == shown("accepted", amount=60000, pays=False)
    assert panel.day_calls == [(panel.company, MONDAY, "2026-11-24")]

  async def test_reads_a_payment_of_everything_due_that_day_as_paying_it(self, panel: Panel) -> None:
    # Betala allt som förfaller: the moms and the AGI as one payment.
    panel.due_day(DUE_DAY)
    await panel.order(amount="84568.00")
    assert await panel.bank_payment() == shown("accepted", amount=84568)

  async def test_does_not_read_the_days_sum_as_paying_an_agi_that_is_not_part_of_it(self, panel: Panel) -> None:
    panel.due_day(due_day({**MOMS, "amount": Decimal(84568)}))
    await panel.order(amount="84568.00")
    assert await panel.bank_payment() == shown("accepted", amount=84568, pays=False)

  async def test_still_shows_the_payment_when_the_day_cannot_be_read(self, panel: Panel) -> None:
    panel.due_day(RuntimeError("vat report failed"))
    await panel.order(amount="84568.00")
    assert await panel.bank_payment() == shown("accepted", amount=84568, pays=False)
    assert len(panel.day_calls) == 1

  async def test_still_finds_a_payment_made_on_the_last_day_once_the_due_date_has_passed(self, panel: Panel) -> None:
    # Signed on Friday 11 December, so it went out on Monday the 14th; read on the Tuesday after, once the bank has executed it.
    panel.clock("2026-12-15T09:00:00+01:00")
    await panel.order("executed", day=MONDAY)
    assert await panel.bank_payment() == shown("executed", day=MONDAY)

  async def test_shows_the_payment_of_this_declaration_when_another_of_the_window_comes_first(self, panel: Panel) -> None:
    # The quarter's moms paid alone on the Friday, the AGI late on the Monday.
    await panel.order(day=MONDAY)
    await panel.order("executed", "60000.00")
    assert await panel.bank_payment() == shown("accepted", day=MONDAY)
    assert panel.day_calls == []

  async def test_reads_only_its_own_due_dates_days_for_an_overdue_period(self, panel: Panel) -> None:
    # October, due Thursday 12 November and still unpaid on 10 December: the November AGI's payment on Friday 11 December is not October's.
    panel.clock("2026-12-10T09:00:00+01:00")
    await panel.agi(10)
    await panel.order()
    data = await panel.data("2026-10")
    assert (data["payment_due_date"], data["bank_payment"]) == ("2026-11-12", None)

  async def test_leaves_out_a_draft_nobody_signed(self, panel: Panel) -> None:
    """A new payment joins it."""
    await panel.world.tax_order("draft", "24568.00", FRIDAY)
    assert await panel.bank_payment() is None

  @pytest.mark.parametrize("status", ["approved", "submitted"])
  async def test_shows_a_payment_nobody_signed_as_not_signed_and_keeps_the_button(self, panel: Panel, status: str) -> None:
    """Approved: claimed for signing, not signed yet. Submitted: a BankID nobody finished; it never executes, and the panel says Inte
    signerad."""
    await panel.order(status)
    assert await panel.bank_payment() == shown(status, signed=False, pays=False)

  # Now is 21:10 on 24 November (the class's clock).
  @pytest.mark.parametrize(
    ("status", "signing"),
    [
      ("awaiting_signature", {"status": "awaiting_signature", "signing_started_at": at("2026-11-24T21:05:00+01:00")}),
      ("awaiting_signature", {"status": "signed", "signing_started_at": at("2026-11-24T19:00:00+01:00")}),
      ("awaiting_second_signer", None),
      ("accepted", None),
      ("executed", None),
    ],
    ids=["its BankID open for five minutes", "its BankID finished, the bank confirming", "signed once", "signed", "paid"],
  )
  async def test_leaves_the_button_out_for_a_signed_payment_of_the_declaration(self, panel: Panel, status: str, signing: dict[str, Any] | None) -> None:
    await panel.order(status, signing=signing)
    assert await panel.bank_payment() == shown(status)

  async def test_keeps_the_button_for_a_bankid_nobody_finished_once_it_can_no_longer_finish(self, panel: Panel) -> None:
    # Abandoned at 19:30; the status sync could not read the bank, so the order still says awaiting_signature 100 minutes on. It never executes.
    await panel.order("awaiting_signature", signing={"status": "awaiting_signature", "signing_started_at": at("2026-11-24T19:30:00+01:00")})
    assert await panel.bank_payment() == shown("awaiting_signature", signed=False, pays=False)

  async def test_reads_no_due_day_for_an_unsigned_payment_larger_than_the_declaration(self, panel: Panel) -> None:
    panel.due_day(DUE_DAY)
    await panel.order("submitted", "84568.00")
    assert await panel.bank_payment() == shown("submitted", amount=84568, signed=False, pays=False)
    assert panel.day_calls == []

  async def test_shows_the_signed_payment_over_an_unsigned_one_of_the_same_days(self, panel: Panel) -> None:
    # The Friday's payment was left unsigned at the bank; the declaration was then paid again, signed, for the Monday.
    await panel.order("submitted")
    await panel.order(day=MONDAY)
    assert await panel.bank_payment() == shown("accepted", day=MONDAY)

  async def test_shows_the_declarations_own_unsigned_payment_when_nothing_pays_it(self, panel: Panel) -> None:
    # The quarter's moms paid alone on the Friday; the AGI's own payment for the Monday was left unsigned at the bank.
    panel.due_day(DUE_DAY)
    await panel.order("submitted", day=MONDAY)
    await panel.order("executed", "60000.00")
    assert await panel.bank_payment() == shown("submitted", day=MONDAY, signed=False, pays=False)

  async def test_keeps_the_button_when_the_declarations_due_that_day_cannot_be_summed(self, panel: Panel) -> None:
    panel.due_day({"ok": False, "code": "VAT_REPORT_GENERATION_FAILED"})
    await panel.order(amount="84568.00")
    assert await panel.bank_payment() == shown("accepted", amount=84568, pays=False)
    assert len(panel.day_calls) == 1

  async def test_reads_no_payments_for_a_period_marked_paid(self, panel: Panel) -> None:
    await panel.session.execute(
      text("UPDATE agi_declarations SET tax_paid_at = :t WHERE company_id = :c"), {"t": at("2026-11-24T20:00:00+00:00"), "c": panel.company}
    )
    await panel.order()
    assert await panel.bank_payment() is None

  async def test_answers_without_it_when_the_payments_cannot_be_read(self, panel: Panel) -> None:
    """It only informs."""
    await panel.order()
    async with failing_statement(panel.session, "FROM payment_orders"):
      data = await panel.data("2026-11")
    assert data == {**FRESH, "payment_due_date": MONDAY, "period_conflict": None, "bank_payment": None}


async def test_a_payment_of_everything_due_that_day_through_the_real_sum(panel: Panel) -> None:
  # The third quarter's moms, 77 404, and the October AGI, both due 12 November.
  panel.clock("2026-11-02T10:00:00+01:00")
  install_skattekonto_owners(panel.monkeypatch)
  panel.world.vat()
  await panel.world.settings(moms_period="quarterly")
  await panel.agi(10)
  await panel.order(amount="101972", day="2026-11-11")
  assert await panel.bank_payment("2026-10") == shown("accepted", amount=101972, day="2026-11-11")


class TestADeclarationHoldingOneRunOfItsMonth:
  """crm#1768."""

  async def _own(self, panel: Panel) -> UUID:
    return await insert_run(panel.session, panel.company, panel.user.id, period_month=10, payment_date="2026-10-25", status="booked")

  async def _other(self, panel: Panel) -> UUID:
    return await insert_run(panel.session, panel.company, panel.user.id, period_month=9, payment_date="2026-10-05", status="approved")

  async def test_carries_the_refusal_the_payment_file_gives_it_in_both_languages(self, panel: Panel) -> None:
    own, other = await self._own(panel), await self._other(panel)
    await panel.agi(10, "generated", salary_run_id=own)
    data = await panel.data("2026-10")
    conflict = data["period_conflict"]
    assert data["total_tax"] == 12000
    assert conflict["code"] == "AGI_PAYMENT_PERIOD_CONFLICT"
    assert conflict["message"].startswith("Lönekörningen för 2026-09 med utbetalning 2026-10-05 hör också till redovisningsperiod 2026-10.")
    assert conflict["message_en"].startswith("The salary run for 2026-09 paid out 2026-10-05 also belongs to reporting period 2026-10.")
    assert conflict["details"]["period"] == "2026-10"
    assert conflict["details"]["other_salary_run_id"] == str(other)
    # The check's own columns are not part of the answer.
    assert set(data) == {*FRESH, "payment_due_date", "period_conflict", "bank_payment"}

  async def test_reads_no_payment_for_a_period_that_may_not_be_paid(self, panel: Panel) -> None:
    panel.clock("2026-11-02T10:00:00+01:00")
    own, _ = await self._own(panel), await self._other(panel)
    await panel.agi(10, "generated", salary_run_id=own)
    await panel.order(day="2026-11-11")
    assert await panel.bank_payment("2026-10") is None

  async def test_answers_null_for_a_single_run_month_and_for_a_filed_declaration(self, panel: Panel) -> None:
    own = await self._own(panel)
    agi = await panel.agi(10, "generated", salary_run_id=own)
    assert (await panel.data("2026-10"))["period_conflict"] is None

    await self._other(panel)
    await panel.session.execute(text("UPDATE agi_declarations SET status = 'submitted' WHERE id = :id"), {"id": agi})
    async with failing_statement(panel.session, "salary_runs"):
      assert (await panel.data("2026-10"))["period_conflict"] is None

  async def test_fails_the_read_when_the_runs_cannot_be_read(self, panel: Panel) -> None:
    await panel.agi(10, "generated", salary_run_id=await self._own(panel))
    async with failing_statement(panel.session, "FROM salary_runs"), panel.session.begin_nested() as savepoint:
      res = await panel.get("2026-10")
      await savepoint.rollback()
    assert res.status_code >= 500
