"""Port of src/lib/payments/orders/__tests__/prepare-skattekonto-source.test.ts: a bank payment in to the skattekonto named from a filed
declaration: the momsdeklaration's ruta 49 or the AGI's skatt + avgifter, the banking day before its due date, the company OCR, the synced
saldo shown and never netted, and the same doors closed as for any bank payment. The momsdeklaration and its deadline are mocked as in the
TS; the AGI is a row."""

from datetime import datetime
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.payment_prepare_world import DUE, OCR, SkattekontoWorld, install_skattekonto_owners, refused
from api.transactions.payments import initiation_provider
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

VAT_Q3 = {"kind": "vat_declaration", "periodType": "quarterly", "year": 2026, "period": 3}


def agi(month: int) -> dict[str, Any]:
  return {"kind": "agi", "year": 2026, "month": month}


def at(iso: str) -> datetime:
  return datetime.fromisoformat(iso)


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> SkattekontoWorld:
  install_skattekonto_owners(monkeypatch)
  world = await SkattekontoWorld.build(session, company, user, monkeypatch)
  assert isinstance(world, SkattekontoWorld)
  await world.org("554466-8808")
  # A charge the synced skattekonto knows of: a declaration source never reads it.
  await world.charges((DUE, -90000))
  await world.saldo(5000)
  world.vat()
  return world


async def paid(world: SkattekontoWorld) -> tuple[str, str]:
  [order] = await world.orders()
  return str(order["amount"]), order["requested_execution_date"].isoformat()


# No AGI due the same day here: moms and AGI together are test_payments_order_prepare_skattekonto_due_date.py.
class TestFromAMomsdeklaration:
  async def test_pays_ruta_49_as_filed_the_banking_day_before_the_deadline(self, world: SkattekontoWorld) -> None:
    outcome = await world.prepare(source=VAT_Q3)
    assert outcome.ok, outcome
    # 96 755 - 19 351 = 77 404: whole kronor per ruta, the saldo of 5 000 not netted, nor the next charge paid.
    assert await paid(world) == ("77404.00", "2026-11-11")
    assert (await world.orders())[0]["reference"] == OCR
    assert outcome.data["warnings"] == []
    assert outcome.data["source"] == {
      "kind": "vat_declaration",
      "tax_period": "2026-Q3",
      "declared": 77404,
      "due_date": DUE,
      "filed": True,
      "paid_at": None,
      "payable": 77404,
      "nothing_due": None,
      "paid_from": "2026-09-30",
    }
    assert outcome.data["balance"] == {"saldo": 5000, "fetched_at": "2026-10-15T06:00:00.000Z"}

  async def test_answers_the_payment_on_a_dry_run_with_the_declaration_and_the_saldo_and_writes_nothing(self, world: SkattekontoWorld) -> None:
    preview = (await world.prepare(source=VAT_Q3, dryRun=True)).preview
    assert (preview["amount"], preview["requested_execution_date"], preview["due"]) == (77404, "2026-11-11", None)
    assert (preview["source"]["declared"], preview["source"]["due_date"], preview["balance"]["saldo"]) == (77404, DUE, 5000)
    assert preview["payee"] == {"type": "bankgiro", "label": "BG 5050-1055", "name": "Skatteverket"}
    assert await world.written() == (0, 0)

  async def test_refuses_a_declaration_that_asks_for_nothing_says_why_and_pays_an_amount_the_person_enters(self, world: SkattekontoWorld) -> None:
    world.vat(ruta10="1000", ruta48="4000")
    details = {"reason": "refund", "declared": -3000, "tax_period": "2026-Q3"}
    assert refused(await world.prepare(source=VAT_Q3)) == ("SKATTEKONTO_PAYMENT_NOTHING_DUE", details)
    assert await world.written() == (0, 0)
    assert (await world.prepare(source=VAT_Q3, amount=2500)).ok
    assert await paid(world) == ("2500.00", "2026-11-11")

  async def test_a_period_that_has_not_ended_has_no_declaration_to_pay(self, world: SkattekontoWorld) -> None:
    outcome = await world.prepare(source=VAT_Q3, today="2026-09-30")
    assert refused(outcome) == ("SKATTEKONTO_PAYMENT_NOTHING_DUE", {"reason": "period_not_ended", "declared": 77404, "tax_period": "2026-Q3"})

  async def test_refuses_an_amount_of_zero_or_less_whatever_the_declaration_says(self, world: SkattekontoWorld) -> None:
    computed = world.vat()
    for amount in (0, -77404):
      assert refused(await world.prepare(source=VAT_Q3, amount=amount)) == ("VALIDATION_ERROR", {"field": "amount", "reason": "not_positive"})
    assert computed == []

  async def test_warns_when_not_on_record_as_filed_and_when_the_same_amount_was_executed_since_the_period(self, world: SkattekontoWorld) -> None:
    world.vat(filed=False)
    await world.tax_order("executed", "1200", "2026-10-05", executed_at=at("2026-10-05T09:00:00+00:00"), created_at=at("2026-10-04T09:00:00+00:00"))
    same = await world.tax_order("executed", "77404", "2026-10-06", executed_at=at("2026-10-06T09:00:00+00:00"), created_at=at("2026-10-04T09:00:00+00:00"))
    # The same amount before the period ended pays another declaration.
    await world.tax_order("executed", "77404", "2026-08-12", executed_at=at("2026-08-12T09:00:00+00:00"), created_at=at("2026-08-11T09:00:00+00:00"))
    [filed, duplicate] = (await world.prepare(source=VAT_Q3)).data["warnings"]
    assert filed == {"code": "not_filed"}
    assert (duplicate["code"], duplicate["payment_order_id"], duplicate["executed_at"][:19]) == ("possible_duplicate", str(same), "2026-10-06T09:00:00")

  async def test_is_closed_without_a_payment_capable_bank_connection_before_the_declaration_is_read(self, world: SkattekontoWorld) -> None:
    computed = world.vat()

    async def none(_company_id: Any) -> None:
      return None

    with world.monkeypatch.context() as patch:
      patch.setattr(initiation_provider, "get_payment_initiation_provider", none)
      assert refused(await world.prepare(source=VAT_Q3)) == ("PAYMENTS_UNAVAILABLE", {"reason": "no_provider"})
    await world.change("cash_accounts", world.account, {"currency": "EUR"})
    assert refused(await world.prepare(source=VAT_Q3)) == ("PAYMENT_ORDERS_ACCOUNT_NOT_PAYABLE", {"reason": "not_sek"})
    assert computed == []


class TestFromAnAgi:
  async def test_pays_avdragen_skatt_and_arbetsgivaravgifter_the_banking_day_before_the_12th(self, world: SkattekontoWorld) -> None:
    await world.agi(10)
    source = (await world.prepare(source=agi(10))).data["source"]
    assert await paid(world) == ("30568.00", "2026-11-11")
    assert [source[k] for k in ("kind", "tax_period", "declared", "filed", "paid_from")] == ["agi", "2026-10", 30568, True, "2026-10-01"]

  async def test_warns_late_for_a_month_whose_due_date_has_passed_and_answers_404_for_a_month_without_an_agi(self, world: SkattekontoWorld) -> None:
    # September's AGI was due Monday 2026-10-12: the earliest day the bank takes is Monday 2026-10-19.
    await world.agi(9)
    assert (await world.prepare(source=agi(9))).data["warnings"] == [{"code": "late", "due": "2026-10-12"}]
    assert (await paid(world))[1] == "2026-10-19"
    assert refused(await world.prepare(source=agi(11))) == ("SKATTEKONTO_PAYMENT_AGI_NOT_FOUND", {"tax_period": "2026-11"})

  async def test_refuses_a_declaration_holding_one_run_while_another_live_run_is_paid_out_in_the_month(self, world: SkattekontoWorld) -> None:
    own, other = await world.salary_run(10, "2026-10-25"), await world.salary_run(9, "2026-10-05")
    await world.agi(10, "generated", salary_run_id=own)
    for dry_run in (False, True):
      # An amount entered by hand does not make the declaration payable either.
      outcome = await world.prepare(source=agi(10), amount=30568, dryRun=dry_run)
      code, details = refused(outcome)
      assert (code, details["period"], details["other_salary_run_id"]) == ("AGI_PAYMENT_PERIOD_CONFLICT", "2026-10", str(other))
      assert (details["tax_period"], details["due_date"]) == ("2026-10", DUE)
      start = "Lönekörningen för 2026-09 med utbetalning 2026-10-05 hör också till redovisningsperiod 2026-10."
      assert outcome.message_sv is not None and outcome.message_sv.startswith(start)
    assert await world.written() == (0, 0)

  async def test_pays_a_single_run_month_as_before(self, world: SkattekontoWorld) -> None:
    await world.agi(10, "generated", salary_run_id=await world.salary_run(10, "2026-10-25"))
    source = (await world.prepare(source=agi(10))).data["source"]
    assert (source["kind"], source["declared"], source["filed"]) == ("agi", 30568, False)
    assert (await paid(world))[0] == "30568.00"

  async def test_refuses_a_month_already_marked_paid_unless_the_person_enters_an_amount(self, world: SkattekontoWorld) -> None:
    await world.agi(10, "accepted", tax_paid_at=at("2026-11-12T00:00:00+00:00"))
    details = {"reason": "already_paid", "declared": 30568, "tax_period": "2026-10"}
    assert refused(await world.prepare(source=agi(10))) == ("SKATTEKONTO_PAYMENT_NOTHING_DUE", details)
    assert (await world.prepare(source=agi(10), amount=100)).ok
