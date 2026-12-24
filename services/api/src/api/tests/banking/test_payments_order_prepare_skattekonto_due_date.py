"""Port of src/lib/payments/orders/__tests__/prepare-skattekonto-due-date.test.ts: a bank payment in to the skattekonto of everything
declared due on one day (source due_date), and the warning a declaration paid on its own gives when another one is due the same day: moms
and AGI due on the 12th are paid together (crm#1260). The momsdeklaration and its deadline are mocked as in the TS; the AGIs are rows."""

from datetime import datetime
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.reports import service as reports_service
from api.tests.banking.payment_prepare_world import DUE, SkattekontoWorld, install_skattekonto_owners, refused
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

DAY = {"kind": "due_date", "dueDate": DUE}
VAT_Q3 = {"kind": "vat_declaration", "periodType": "quarterly", "year": 2026, "period": 3}
AGI_OCT = {"kind": "agi", "year": 2026, "month": 10}
MOMS_PART = {"source": "vat_declaration", "period": "2026-Q3", "amount": 77404}
AGI_PART = {"source": "agi", "period": "2026-10", "amount": 30568}


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> SkattekontoWorld:
  install_skattekonto_owners(monkeypatch)
  world = await SkattekontoWorld.build(session, company, user, monkeypatch)
  assert isinstance(world, SkattekontoWorld)
  await world.org("554466-8808")
  await world.settings(vat_registered=True, moms_period="quarterly")
  await world.saldo(5000)
  await world.agi(10)
  await world.agi(9)
  world.vat()
  return world


async def paid(world: SkattekontoWorld) -> tuple[str, str]:
  """The payment the case made, taken away so the next one starts from none."""
  [order] = await world.orders()
  await world.session.execute(text("UPDATE payment_orders SET status = 'cancelled' WHERE id = :id"), {"id": order["id"]})
  return str(order["amount"]), order["requested_execution_date"].isoformat()


async def no_agi(world: SkattekontoWorld) -> None:
  await world.session.execute(text("DELETE FROM agi_declarations WHERE company_id = :c"), {"c": world.company})


class TestSourceDueDate:
  async def test_pays_the_quarters_moms_and_the_october_agi_as_one_payment_and_lists_the_parts(self, world: SkattekontoWorld) -> None:
    outcome = await world.prepare(source=DAY)
    assert outcome.ok, outcome
    # 77 404 + 30 568; the saldo of 5 000 is shown, never netted.
    assert await paid(world) == ("107972.00", "2026-11-11")
    assert (outcome.data["warnings"], outcome.data["source"], outcome.data["balance"]["saldo"]) == ([], None, 5000)
    assert outcome.data["combined"] == {"due_date": DUE, "total": 107972, "components": [MOMS_PART, AGI_PART], "excluded": []}

  async def test_answers_the_same_on_a_dry_run_and_writes_nothing(self, world: SkattekontoWorld) -> None:
    preview = (await world.prepare(source=DAY, dryRun=True)).preview
    assert (preview["amount"], preview["requested_execution_date"], preview["due"]) == (107972, "2026-11-11", None)
    assert preview["combined"]["total"] == 107972
    assert await world.written() == (0, 0)

  async def test_with_one_declaration_due_that_day_pays_exactly_what_that_declaration_named_on_its_own_pays(self, world: SkattekontoWorld) -> None:
    await no_agi(world)
    single, single_paid = await world.prepare(source=VAT_Q3), await paid(world)
    day, day_paid = await world.prepare(source=DAY), await paid(world)
    assert day_paid == single_paid == ("77404.00", "2026-11-11")
    assert {k: v for k, v in day.data.items() if k not in ("order", "combined")} == {k: v for k, v in single.data.items() if k != "order"}
    assert day.data["combined"] == {"due_date": DUE, "total": 77404, "components": [MOMS_PART], "excluded": []}

    # And refuses the same way when that one declaration asks for nothing.
    world.vat(ruta10="1000", ruta48="4000")
    alone = refused(await world.prepare(source=VAT_Q3))
    assert refused(await world.prepare(source=DAY)) == alone
    assert (alone[0], alone[1]["reason"]) == ("SKATTEKONTO_PAYMENT_NOTHING_DUE", "refund")

  async def test_leaves_a_refund_in_ruta_49_out_and_reports_it_the_agi_is_paid_in_full(self, world: SkattekontoWorld) -> None:
    world.vat(ruta10="1000", ruta48="4000")
    data = (await world.prepare(source=DAY)).data
    assert (await paid(world))[0] == "30568.00"
    assert (data["source"]["kind"], data["source"]["tax_period"], data["source"]["payable"]) == ("agi", "2026-10", 30568)
    assert data["combined"] == {
      "due_date": DUE,
      "total": 30568,
      "components": [AGI_PART],
      "excluded": [{"source": "vat_declaration", "period": "2026-Q3", "declared": -3000, "reason": "refund"}],
    }

  async def test_names_the_declaration_in_a_not_filed_or_possible_duplicate_warning_when_the_payment_pays_several(self, world: SkattekontoWorld) -> None:
    await world.agi(10, "generated")
    before = {
      "executed_at": datetime.fromisoformat("2026-10-25T09:00:00+00:00"),
      "created_at": datetime.fromisoformat("2026-10-24T00:00:00+00:00"),
    }
    earlier = await world.tax_order("executed", "30568", "2026-10-23", **before)
    [filed, duplicate] = (await world.prepare(source=DAY)).data["warnings"]
    named = {"source": "agi", "period": "2026-10"}
    assert filed == {"code": "not_filed", **named}
    executed_at = duplicate.pop("executed_at")
    assert (duplicate, executed_at[:19]) == ({"code": "possible_duplicate", "payment_order_id": str(earlier), **named}, "2026-10-25T09:00:00")

  async def test_refuses_a_day_with_nothing_declared_unless_the_person_enters_an_amount(self, world: SkattekontoWorld) -> None:
    await world.settings(vat_registered=False, moms_period=None)
    await no_agi(world)
    details = {"reason": "no_declaration", "due_date": DUE, "excluded": []}
    assert refused(await world.prepare(source=DAY)) == ("SKATTEKONTO_PAYMENT_NOTHING_DUE", details)
    assert (await world.prepare(source=DAY, amount=2500)).ok
    assert await paid(world) == ("2500.00", "2026-11-11")


class TestADeclarationPaidOnItsOwnWithAnotherDueTheSameDay:
  async def test_warns_same_due_date_parts_naming_the_agi_the_sum_of_both_and_the_combined_source(self, world: SkattekontoWorld) -> None:
    computed = world.vat()
    outcome = await world.prepare(source=VAT_Q3)
    # Still the moms alone: the warning informs, it changes nothing paid.
    assert (await paid(world))[0] == "77404.00"
    assert outcome.data["warnings"] == [
      {
        "code": "same_due_date_parts",
        "due": DUE,
        "parts": [AGI_PART],
        "total": 107972,
        "replaces_draft": False,
        "suggested_source": {"source": "due_date", "due_date": DUE},
      }
    ]
    # The moms the caller resolved is not computed a second time.
    assert computed == [("quarterly", 2026, 3)]

  async def test_adds_to_an_unapproved_draft_of_the_same_day_instead_of_replacing_it(self, world: SkattekontoWorld) -> None:
    draft = await world.tax_order("draft", "77404")
    preview = (await world.prepare(source=AGI_OCT, dryRun=True)).preview
    assert preview["replaces_drafts"] == 0
    assert preview["merges_into"] == {"payment_order_id": str(draft), "status": "draft", "amount": 77404, "total": 107972}
    [warning] = preview["warnings"]
    assert (warning["code"], warning["parts"], warning["total"], warning["replaces_draft"]) == ("same_due_date_parts", [MOMS_PART], 107972, False)

  async def test_does_not_warn_when_the_other_declaration_due_that_day_asks_for_nothing_or_none_is_due(self, world: SkattekontoWorld) -> None:
    world.vat(ruta10="1000", ruta48="4000")
    assert (await world.prepare(source=AGI_OCT)).data["warnings"] == []
    world.vat()
    # September's AGI is due 2026-10-12: nothing else is due that day.
    late = await world.prepare(source={"kind": "agi", "year": 2026, "month": 9})
    assert late.data["warnings"] == [{"code": "late", "due": "2026-10-12"}]

  async def test_leaves_the_warning_out_never_the_payment_when_the_other_declarations_cannot_be_read(self, world: SkattekontoWorld) -> None:
    async def failing(*_: Any, **__: Any) -> Any:
      raise ValueError("no fiscal period")

    world.monkeypatch.setattr(reports_service, "compute_vat_declaration", failing)
    data = (await world.prepare(source=AGI_OCT)).data
    assert (data["warnings"], data["source"]["kind"], data["source"]["payable"]) == ([], "agi", 30568)
    assert (await paid(world))[0] == "30568.00"


class TestADayWhoseAgiHoldsOneRunOfItsMonth:
  async def test_refuses_the_day_says_why_and_writes_nothing(self, world: SkattekontoWorld) -> None:
    own, other = await world.salary_run(10, "2026-10-25"), await world.salary_run(9, "2026-10-05")
    await world.agi(10, "generated", salary_run_id=own)
    outcome = await world.prepare(source=DAY)
    code, details = refused(outcome)
    assert (code, details["tax_period"], details["due_date"], details["other_salary_run_id"]) == (
      "AGI_PAYMENT_PERIOD_CONFLICT",
      "2026-10",
      DUE,
      str(other),
    )
    assert "så dess belopp betalas inte från Accounted" in (outcome.message_sv or "")
    assert await world.written() == (0, 0)
