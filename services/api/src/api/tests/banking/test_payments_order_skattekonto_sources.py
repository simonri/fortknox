"""Port of src/lib/payments/orders/__tests__/skattekonto-sources.test.ts: what a declaration asks to have on the skattekonto (the
momsdeklaration's ruta 49 as filed and the AGI's skatt + avgifter) with the day the money must be there, everything declared due on one day,
and the source fields every door shares. The momsdeklaration and its deadline are mocked as in the TS; the settings, the AGIs, the runs and
the AGI deadline are rows."""

from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.reports import service as reports_service
from api.tax import service as tax_service
from api.tests.banking.payment_prepare_world import DUE, SkattekontoWorld, install_skattekonto_owners
from api.transactions.payments.order_skattekonto_sources import (
  SkattekontoSourceFields,
  resolve_skattekonto_due_date,
  resolve_skattekonto_source,
  to_skattekonto_source,
)
from api.vat import service as vat_service
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

TODAY = "2026-10-16"
VAT_Q3 = {"kind": "vat_declaration", "periodType": "quarterly", "year": 2026, "period": 3}
Q3_DEADLINE = {"tax_period": "2026-Q3", "due_date": DUE, "filed": True}
PAID_AT = datetime(2026, 11, 12, tzinfo=UTC)


def agi(month: int) -> dict[str, Any]:
  return {"kind": "agi", "year": 2026, "month": month}


class World(SkattekontoWorld):
  """The declarations of a company, and what was asked of the momsdeklaration's owners."""

  def declares(self, ruta10: str = "0", ruta48: str = "0", end: str = "2026-09-30") -> None:
    rutor = {"ruta10": Decimal(ruta10), "ruta48": Decimal(ruta48), "ruta49": Decimal(ruta10) - Decimal(ruta48)}
    self.declaration: dict[str, Any] | Exception = {"declaration": {"rutor": rutor, "period": {"start": "2026-07-01", "end": end}}}

  def watch(self) -> None:
    self.deadline: Callable[[Mapping[str, Any]], dict[str, Any]] = lambda _: Q3_DEADLINE
    self.computed: list[tuple[Any, ...]] = []
    self.placed: list[Mapping[str, Any]] = []

    async def compute(_session: Any, _company: Any, *period: Any, fiscal_period_id: Any = None) -> dict[str, Any]:
      self.computed.append((*period, fiscal_period_id))
      if isinstance(self.declaration, Exception):
        raise self.declaration
      return self.declaration

    async def deadline(_session: Any, _company: Any, input_: Mapping[str, Any]) -> dict[str, Any]:
      self.placed.append(input_)
      return self.deadline(input_)

    self.monkeypatch.setattr(reports_service, "compute_vat_declaration", compute)
    self.monkeypatch.setattr(vat_service, "vat_period_deadline", deadline)

  async def resolve(self, source: Mapping[str, Any]) -> dict[str, Any]:
    return await resolve_skattekonto_source(self.session, self.company, source, TODAY)

  async def due(self, source: Mapping[str, Any], *keys: str) -> tuple[Any, ...]:
    """The named values of what the declaration asks for."""
    resolved = await self.resolve(source)
    assert resolved["ok"], resolved
    return tuple(resolved["due"][key] for key in keys)

  async def due_date(self, known: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return await resolve_skattekonto_due_date(self.session, self.company, DUE, TODAY, known)

  async def no_agi(self) -> None:
    await self.session.execute(text("DELETE FROM agi_declarations WHERE company_id = :c"), {"c": self.company})

  async def two_runs(self, month: int) -> tuple[UUID, UUID]:
    """The declaration's own run of the month, and the month before's paid out in it too."""
    return await self.salary_run(month, f"2026-{month:02d}-25"), await self.salary_run(month - 1, f"2026-{month:02d}-05")


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  install_skattekonto_owners(monkeypatch)
  world = await World.build(session, company, user, monkeypatch)
  assert isinstance(world, World)
  await world.settings(vat_registered=True, vat_taxable_base_over_40m=False)
  world.watch()
  return world


@pytest.mark.asyncio
class TestResolveAMomsdeklaration:
  async def test_asks_for_ruta_49_as_filed_whole_kronor_per_ruta_by_the_period_deadline(self, world: World) -> None:
    # 25 000,90 out, 6 250,40 in: filed as 25 000 - 6 250 = 18 750.
    world.declares("25000.9", "6250.4")
    assert await world.resolve(VAT_Q3) == {
      "ok": True,
      "due": {
        "kind": "vat_declaration",
        "tax_period": "2026-Q3",
        "declared": 18750,
        "due_date": "2026-11-12",
        "filed": True,
        "paid_at": None,
        "payable": 18750,
        "nothing_due": None,
        "paid_from": "2026-09-30",
      },
    }
    assert world.computed == [("quarterly", 2026, 3, None)]
    assert world.placed == [{"periodType": "quarterly", "year": 2026, "period": 3}]

  async def test_asks_for_nothing_when_a_refund_or_zero_or_the_period_has_not_ended(self, world: World) -> None:
    asked = ("declared", "payable", "nothing_due")
    world.declares("1000", "4000")
    assert await world.due(VAT_Q3, *asked) == (-3000, None, "refund")
    world.declares()
    assert await world.due(VAT_Q3, *asked) == (0, None, "zero")
    world.declares("5000", end="2026-12-31")
    assert await world.due({**VAT_Q3, "period": 4}, *asked) == (5000, None, "period_not_ended")
    # On its last day a period has not ended either.
    world.declares("5000", end=TODAY)
    assert await world.due(VAT_Q3, *asked) == (5000, None, "period_not_ended")

  async def test_says_when_the_period_is_not_on_record_as_filed_and_passes_a_yearly_rakenskapsar_through(self, world: World) -> None:
    world.declares("2500", end="2026-06-30")
    world.deadline = lambda _: {"tax_period": "2025/2026", "due_date": "2026-08-26", "filed": False}
    fiscal_period = str(uuid4())
    source = {"kind": "vat_declaration", "periodType": "yearly", "year": 2026, "period": 1, "fiscalPeriodId": fiscal_period}
    assert await world.due(source, "tax_period", "filed", "payable") == ("2025/2026", False, 2500)
    assert world.computed == [("yearly", 2026, 1, fiscal_period)]

  async def test_answers_vat_report_generation_failed_when_the_declaration_cannot_be_computed(self, world: World) -> None:
    world.declaration = RuntimeError("no fiscal period")
    assert await world.resolve(VAT_Q3) == {"ok": False, "code": "VAT_REPORT_GENERATION_FAILED", "details": {"reason": "no fiscal period"}}

  async def test_answers_a_database_error_with_its_own_message_never_the_statement_or_its_parameters(self, world: World) -> None:
    async def failing(session: AsyncSession, *_: Any, **__: Any) -> None:
      await session.execute(text("SELECT nope FROM companies WHERE id::text = :secret"), {"secret": "HEMLIGT"})

    world.monkeypatch.setattr(reports_service, "compute_vat_declaration", failing)
    reason = 'column "nope" does not exist'
    assert await world.resolve(VAT_Q3) == {"ok": False, "code": "VAT_REPORT_GENERATION_FAILED", "details": {"reason": reason}}


@pytest.mark.asyncio
class TestResolveAnArbetsgivardeklaration:
  async def test_asks_for_avdragen_skatt_and_arbetsgivaravgifter_due_the_12th_of_the_next_month(self, world: World) -> None:
    await world.agi(10)
    # Another month's declaration is not the one asked for.
    await world.agi(9, total_tax=1)
    assert await world.resolve(agi(10)) == {
      "ok": True,
      "due": {
        "kind": "agi",
        "tax_period": "2026-10",
        "declared": 30568,
        "due_date": "2026-11-12",
        "filed": True,
        "paid_at": None,
        "payable": 30568,
        "nothing_due": None,
        "paid_from": "2026-10-01",
      },
    }

  async def test_is_due_the_17th_in_august_and_january_on_the_next_banking_day_and_the_12th_above_sek_40m(self, world: World) -> None:
    await world.agi(7)
    await world.agi(12)
    assert await world.due(agi(7), "due_date") == ("2026-08-17",)
    # 17 January 2027 is a Sunday.
    assert await world.due(agi(12), "due_date") == ("2027-01-18",)
    # Above the SEK 40M VAT taxable base the AGI is filed on the 26th but paid by the 12th.
    await world.settings(vat_taxable_base_over_40m=True)
    assert await world.due(agi(7), "due_date") == ("2026-08-12",)

  async def test_asks_for_nothing_once_the_month_is_marked_paid_and_says_when_the_agi_is_not_filed(self, world: World) -> None:
    await world.agi(10, "generated", total_tax=1000, total_avgifter=314, tax_paid_at=PAID_AT)
    assert await world.due(agi(10), "declared", "payable", "nothing_due", "filed") == (1314, None, "already_paid", False)

    # Filed outside Fortknox: the month's deadline is completed.
    await world.agi(10, "exported", total_tax=1000, total_avgifter=314)
    assert await world.due(agi(10), "payable", "filed") == (1314, False)
    await world.session.execute(
      text("""
        INSERT INTO deadlines (company_id, user_id, title, due_date, deadline_type, tax_deadline_type, tax_period, is_completed)
        VALUES (:c, :u, 'AGI', :d, 'tax', 'arbetsgivardeklaration', '2026-10', true)
      """),
      {"c": world.company, "u": world.user, "d": date.fromisoformat(DUE)},
    )
    assert await world.due(agi(10), "payable", "filed") == (1314, True)

  async def test_answers_skattekonto_payment_agi_not_found_for_a_month_without_an_agi(self, world: World) -> None:
    assert await world.resolve(agi(10)) == {"ok": False, "code": "SKATTEKONTO_PAYMENT_AGI_NOT_FOUND", "details": {"tax_period": "2026-10"}}


@pytest.mark.asyncio
class TestAnAgiHoldingOneRunOfItsMonth:
  """crm#1768."""

  async def test_refuses_an_unfiled_declaration_while_another_live_run_is_paid_out_in_the_month_naming_it(self, world: World) -> None:
    own, other = await world.two_runs(10)
    await world.agi(10, "generated", salary_run_id=own)
    refusal = await world.resolve(agi(10))
    assert (refusal["ok"], refusal["code"]) == (False, "AGI_PAYMENT_PERIOD_CONFLICT")
    named = {"period": "2026-10", "tax_period": "2026-10", "due_date": "2026-11-12", "other_salary_run_id": str(other)}
    assert named.items() <= refusal["details"].items()
    start = "Lönekörningen för 2026-09 med utbetalning 2026-10-05 hör också till redovisningsperiod 2026-10."
    assert refusal["messageSv"].startswith(start)

  async def test_pays_a_single_run_month_as_before(self, world: World) -> None:
    await world.agi(10, "generated", salary_run_id=await world.salary_run(10, "2026-10-25"))
    assert await world.due(agi(10), "declared", "payable", "filed") == (30568, 30568, False)

  async def test_pays_a_filed_declaration_as_before(self, world: World) -> None:
    own, _ = await world.two_runs(10)
    await world.agi(10, "submitted", salary_run_id=own)
    assert await world.due(agi(10), "declared", "payable", "filed") == (30568, 30568, True)

  async def test_answers_a_month_marked_paid_as_already_paid_as_before(self, world: World) -> None:
    own, _ = await world.two_runs(10)
    await world.agi(10, "generated", salary_run_id=own, tax_paid_at=PAID_AT)
    assert await world.due(agi(10), "payable", "nothing_due") == (None, "already_paid")

  async def test_raises_when_the_runs_cannot_be_read_so_nothing_is_paid(self, world: World) -> None:
    await world.agi(10, "generated", salary_run_id=await world.salary_run(10, "2026-10-25"))

    async def failing(*_: Any) -> None:
      raise RuntimeError("boom")

    world.monkeypatch.setattr(tax_service, "read_agi_payment_period_conflict", failing)
    with pytest.raises(RuntimeError, match="boom"):
      await world.resolve(agi(10))


class TestTheSourceFields:
  def accepts(self, **fields: Any) -> bool:
    try:
      SkattekontoSourceFields.model_validate(fields)
    except ValidationError:
      return False
    return True

  def source(self, **fields: Any) -> dict[str, Any] | None:
    return to_skattekonto_source(SkattekontoSourceFields.model_validate(fields))

  def test_needs_each_sources_period_and_no_period_without_a_source(self) -> None:
    quarter = {"source": "vat_declaration", "period_type": "quarterly", "year": 2026, "period": 3}
    assert self.accepts(**quarter)
    assert not self.accepts(source="vat_declaration", year=2026)
    assert not self.accepts(**{**quarter, "period": 5})
    assert not self.accepts(**quarter, fiscal_period_id="6f0c4a63-2c4e-4d5e-9a3f-0e2b4c6d8a10")
    assert not self.accepts(source="agi", year=2026)
    assert not self.accepts(year=2026, month=9)
    assert self.accepts()
    assert self.accepts(source="next_charge")

  def test_needs_the_day_for_due_date_a_real_date_and_no_declaration_period_beside_it(self) -> None:
    assert self.accepts(source="due_date", due_date="2026-11-12")
    assert not self.accepts(source="due_date")
    assert not self.accepts(source="due_date", due_date="2026-02-30")
    assert not self.accepts(source="due_date", due_date="12/11/2026")
    assert not self.accepts(source="due_date", due_date="2026-11-12", year=2026)
    assert not self.accepts(source="agi", year=2026, month=10, due_date="2026-11-12")
    assert not self.accepts(due_date="2026-11-12")

  def test_turns_the_fields_into_a_source_and_the_next_charge_into_none(self) -> None:
    assert self.source(source="due_date", due_date="2026-11-12") == {"kind": "due_date", "dueDate": "2026-11-12"}
    assert self.source(source="vat_declaration", period_type="monthly", year=2026, period=9) == {
      "kind": "vat_declaration",
      "periodType": "monthly",
      "year": 2026,
      "period": 9,
      "fiscalPeriodId": None,
    }
    assert self.source(source="agi", year=2026, month=9) == {"kind": "agi", "year": 2026, "month": 9}
    assert self.source(source="next_charge") is None
    assert self.source() is None


def _vat_deadlines(input_: Mapping[str, Any]) -> dict[str, Any]:
  """The moms deadline of each period: Q3 and September (monthly, below SEK 40M) are due with the October AGI."""
  kind, year, period = input_["periodType"], input_["year"], input_["period"]
  due = {("quarterly", 2026, 3): DUE, ("monthly", 2026, 9): DUE, ("monthly", 2026, 10): "2026-12-14"}
  tax_period = f"{year}-Q{period}" if kind == "quarterly" else f"{year}-{period:02d}"
  return {"tax_period": tax_period, "due_date": due.get((kind, year, period), "2026-01-01"), "filed": True}


MOMS_PART = {"source": "vat_declaration", "period": "2026-Q3", "amount": 77404}
AGI_PART = {"source": "agi", "period": "2026-10", "amount": 30568}


@pytest.mark.asyncio
class TestEverythingDeclaredDueOnOneDay:
  @pytest_asyncio.fixture(autouse=True)
  async def declared(self, world: World) -> None:
    await world.settings(moms_period="quarterly")
    await world.agi(10)
    await world.agi(9)
    world.deadline = _vat_deadlines
    world.declares("96755.6", "19351.3")

  async def test_sums_the_quarters_moms_and_the_october_agi_due_the_same_12_november(self, world: World) -> None:
    result = await world.due_date()
    assert result["combined"] == {"due_date": DUE, "total": 107972, "components": [MOMS_PART, AGI_PART], "excluded": []}
    assert [part["kind"] for part in result["parts"]] == ["vat_declaration", "agi"]
    # Only the quarter that ended before the day is placed, and computed once.
    assert world.placed == [{"periodType": "quarterly", "year": 2026, "period": 3}]
    assert world.computed == [("quarterly", 2026, 3, None)]

  async def test_keeps_only_the_periods_whose_own_deadline_is_the_day(self, world: World) -> None:
    # The September AGI and the October moms are not due then.
    await world.settings(moms_period="monthly")
    components = (await world.due_date())["combined"]["components"]
    assert [c["period"] for c in components] == ["2026-09", "2026-10"]
    assert world.computed == [("monthly", 2026, 9, None)]

  async def test_leaves_a_refund_out_and_reports_it_never_netted_against_the_agi(self, world: World) -> None:
    world.declares("1000", "4000")
    refund = {"source": "vat_declaration", "period": "2026-Q3", "declared": -3000, "reason": "refund"}
    assert (await world.due_date())["combined"] == {"due_date": DUE, "total": 30568, "components": [AGI_PART], "excluded": [refund]}

  async def test_reads_no_moms_for_a_company_that_does_not_report_it_and_nothing_for_a_day_without_declarations(self, world: World) -> None:
    # A cadence left from before the company was deregistered reads no moms either.
    for moms_period in ("quarterly", None):
      await world.settings(vat_registered=False, moms_period=moms_period)
      combined = (await world.due_date())["combined"]
      assert (combined["total"], combined["components"]) == (30568, [AGI_PART])
      assert world.placed == []

    await world.no_agi()
    assert await world.due_date() == {"ok": True, "combined": {"due_date": DUE, "total": 0, "components": [], "excluded": []}, "parts": []}

  async def test_takes_a_declaration_the_caller_resolved_already_instead_of_reading_it_again(self, world: World) -> None:
    known = {"source": VAT_Q3, "due": (await world.resolve(VAT_Q3))["due"]}
    world.computed.clear()
    world.placed.clear()
    assert (await world.due_date(known))["combined"]["total"] == 107972
    assert (world.placed, world.computed) == ([], [])

  async def test_refuses_the_day_when_its_agi_holds_one_run_while_another_is_paid_out_in_the_month(self, world: World) -> None:
    own, other = await world.two_runs(10)
    await world.agi(10, "generated", salary_run_id=own)
    refusal = await world.due_date()
    assert (refusal["ok"], refusal["code"]) == (False, "AGI_PAYMENT_PERIOD_CONFLICT")
    assert {"tax_period": "2026-10", "due_date": DUE, "other_salary_run_id": str(other)}.items() <= refusal["details"].items()
    assert "hör också till redovisningsperiod 2026-10" in refusal["messageSv"]

  async def test_pays_the_day_as_before_when_the_refused_agi_is_not_due_that_day(self, world: World) -> None:
    # The September AGI holds one of two runs paid in September; it was due 12 October, not on the day.
    own, _ = await world.two_runs(9)
    await world.agi(9, "generated", salary_run_id=own)
    assert (await world.due_date())["combined"]["total"] == 107972
    september = await world.resolve(agi(9))
    assert (september["code"], september["details"]["due_date"]) == ("AGI_PAYMENT_PERIOD_CONFLICT", "2026-10-12")

  async def test_answers_vat_report_generation_failed_when_the_moms_due_that_day_cannot_be_computed(self, world: World) -> None:
    world.declaration = RuntimeError("no fiscal period")
    result = await world.due_date()
    assert (result["ok"], result["code"]) == (False, "VAT_REPORT_GENERATION_FAILED")
