"""Port of src/lib/payments/orders/__tests__/prepare-skattekonto.test.ts: a bank payment in to the skattekonto of what the next charge
lacks, over real charges, saldo, orders and create_skattekonto_payment_order. The OCR number is skatteverket's
answer, faked over the same rows while it is a stub (payment_prepare_world)."""

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.skatteverket import service as skatteverket_service
from api.tax import service as tax_service
from api.tests.banking.payment_prepare_world import DUE, IBAN, OCR, SkattekontoWorld, install_skattekonto_owners, refused
from api.transactions.payments import initiation_provider, order_prepare_skattekonto
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> SkattekontoWorld:
  install_skattekonto_owners(monkeypatch)
  world = await SkattekontoWorld.build(session, company, user, monkeypatch)
  assert isinstance(world, SkattekontoWorld)
  await world.org("554466-8808")
  await world.charges((DUE, -12000), (DUE, -3000))
  await world.saldo(4000)
  return world


async def only_order(world: SkattekontoWorld) -> dict[str, Any]:
  [order] = await world.orders()
  return order


async def paid(world: SkattekontoWorld) -> tuple[str, str]:
  order = await only_order(world)
  return str(order["amount"]), order["requested_execution_date"].isoformat()


class TestOwnerValues:
  async def test_the_owner_values_are_accounteds(self) -> None:
    assert skatteverket_service.SKATTEKONTO_BANKGIRO == "5050-1055"
    assert tuple(tax_service.AGI_RECEIPT_STATUSES) == ("submitted", "accepted")


class TestPrepareSkattekontoPaymentOrder:
  async def test_pays_in_what_the_next_charge_lacks_the_banking_day_before_skatteverket_draws_it(self, world: SkattekontoWorld) -> None:
    outcome = await world.prepare()
    assert outcome.ok, outcome
    order = await only_order(world)
    assert outcome.data["order"]["id"] == str(order["id"])
    rest = {key: value for key, value in outcome.data.items() if key != "order"}
    assert rest == {"warnings": [], "replaced_draft_ids": [], "source": None, "balance": None}
    debtor = order["debtor_snapshot"]
    assert [debtor[k] for k in ("iban", "bic", "bank_name", "currency")] == [IBAN, "ESSESESS", "SEB", "SEK"]
    assert (order["purpose"], order["user_id"], order["cash_account_id"]) == ("skattekonto", world.user, world.account)
    # The payee is the database's to set: the caller sends none.
    assert (order["payee_bankgiro"], order["payee_name"], order["reference"]) == ("50501055", "Skatteverket", OCR)
    assert await paid(world) == ("11000.00", "2026-11-11")

  async def test_stays_the_next_charge_by_default_no_declaration_is_read(self, world: SkattekontoWorld) -> None:
    async def read(*_: Any, **__: Any) -> Any:
      raise AssertionError("a declaration was read")

    for name in ("resolve_skattekonto_source", "resolve_skattekonto_due_date"):
      world.monkeypatch.setattr(order_prepare_skattekonto, name, read)
    preview = (await world.prepare(dryRun=True)).preview
    assert (preview["amount"], preview["source"], "combined" in preview) == (11000, None, False)

  async def test_takes_the_amount_the_person_enters_rounded_to_ore_and_refuses_zero_or_less(self, world: SkattekontoWorld) -> None:
    await world.prepare(amount=Decimal("1234.567"))
    assert (await paid(world))[0] == "1234.57"
    for amount in ("0", "-5", "0.004"):
      assert refused(await world.prepare(amount=Decimal(amount))) == ("VALIDATION_ERROR", {"field": "amount", "reason": "not_positive"})

  async def test_refuses_when_nothing_is_due_and_no_amount_is_entered_and_pays_an_entered_amount_on_the_earliest_day(self, world: SkattekontoWorld) -> None:
    await world.saldo(20000)
    assert refused(await world.prepare()) == ("SKATTEKONTO_PAYMENT_NOTHING_DUE", None)
    assert await world.written() == (0, 0)
    await world.charges()
    assert (await world.prepare(amount=500)).ok
    # Monday 2026-10-19: the first banking day after today.
    assert await paid(world) == ("500.00", "2026-10-19")

  async def test_subtracts_a_payment_executed_since_the_saldo_was_fetched_from_the_default_amount(self, world: SkattekontoWorld) -> None:
    await world.tax_order("executed", "6000", "2026-10-15", executed_at=datetime.fromisoformat("2026-10-15T09:00:00+00:00"))
    await world.prepare()
    assert (await paid(world))[0] == "5000.00"

  async def test_derives_a_sole_traders_ocr_under_the_legal_form_when_no_charge_has_given_one(self, world: SkattekontoWorld) -> None:
    await world.charges()
    await world.org("800374-0118", "enskild_firma")
    assert (await world.prepare(amount=500)).ok
    assert (await only_order(world))["reference"] == "1980037401181"

  async def test_refuses_without_an_ocr_number_and_uses_the_one_skatteverket_reported(self, world: SkattekontoWorld) -> None:
    await world.org(None)
    assert refused(await world.prepare()) == ("SKATTEKONTO_PAYMENT_OCR_MISSING", None)
    assert await world.written() == (0, 0)
    await world.saldo(4000, OCR)
    assert (await world.prepare()).ok
    assert (await only_order(world))["reference"] == OCR

  async def test_warns_that_a_payment_on_or_after_the_due_date_is_late_and_moves_a_day_the_bank_does_not_take(self, world: SkattekontoWorld) -> None:
    assert (await world.prepare(executionDate=DUE)).data["warnings"] == [{"code": "late", "due": DUE}]
    # Saturday 2026-11-14 becomes Monday 2026-11-16, after the charge is drawn.
    assert (await world.prepare(executionDate="2026-11-14")).data["warnings"] == [
      {"code": "date_moved", "from": "2026-11-14", "to": "2026-11-16"},
      {"code": "late", "due": DUE},
    ]
    assert refused(await world.prepare(executionDate="2026-10-15")) == ("VALIDATION_ERROR", {"field": "execution_date", "reason": "in_the_past"})

  async def test_calls_the_default_late_when_the_charge_is_drawn_on_the_first_day_the_bank_takes(self, world: SkattekontoWorld) -> None:
    # Drawn Monday 2026-10-19: the banking day before it is today, which the bank no longer takes.
    await world.charges(("2026-10-19", -1000))
    await world.saldo(0)
    assert (await world.prepare()).data["warnings"] == [{"code": "late", "due": "2026-10-19"}]
    assert (await paid(world))[1] == "2026-10-19"

  async def test_answers_the_payment_it_would_make_on_a_dry_run_and_writes_nothing(self, world: SkattekontoWorld) -> None:
    draft = await world.tax_order("draft", "3433")
    before = await world.written()
    outcome = await world.prepare(dryRun=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert outcome.preview == {
      "cash_account_id": str(world.account),
      "debtor": {"bank_name": "SEB", "bic": "ESSESESS"},
      "amount": 11000,
      "currency": "SEK",
      "requested_execution_date": "2026-11-11",
      "date_moved_from": None,
      "due": {"date": DUE, "charge": 15000, "balance": 4000, "amount": 11000},
      "payee": {"type": "bankgiro", "label": "BG 5050-1055", "name": "Skatteverket"},
      "reference": {"type": "ocr", "value": OCR},
      "warnings": [],
      "replaces_drafts": 0,
      "merges_into": {"payment_order_id": str(draft), "status": "draft", "amount": 3433, "total": 14433},
      "source": None,
      "balance": None,
    }
    assert (await world.written(), str((await world.row(draft))["amount"])) == (before, "3433")

  async def test_adds_to_the_same_days_order_nobody_signed_yet_and_answers_what_it_was_added_to(self, world: SkattekontoWorld) -> None:
    await world.charges((DUE, -50000))
    agi = await world.tax_order("approved", "30232")
    outcome = await world.prepare(amount=3433)
    assert outcome.ok, outcome
    data = outcome.data
    assert (data["order"]["id"], data["order"]["status"], data["order"]["amount"]) == (str(agi), "draft", 33665)
    assert data["merged_into"] == {"payment_order_id": str(agi), "status": "draft", "amount": 30232, "total": 33665}
    assert data["replaced_draft_ids"] == []
    # Nothing is cancelled any more: the database adds to the day's order.
    assert await paid(world) == ("33665.00", "2026-11-11")

  async def test_lets_another_day_have_its_own_payment_while_one_is_signed(self, world: SkattekontoWorld) -> None:
    await world.tax_order("accepted", "30232")
    assert (await world.prepare(amount=3433, executionDate="2026-11-10")).ok
    assert await paid(world) == ("3433.00", "2026-11-10")

  async def test_refuses_while_the_same_days_payment_is_signed_or_at_the_bank_and_maps_the_database_refusal_the_same_way(self, world: SkattekontoWorld) -> None:
    await world.charges((DUE, -100000))
    signed = await world.tax_order("awaiting_signature", "30232")
    details = {"payment_order_id": str(signed), "status": "awaiting_signature", "requested_execution_date": "2026-11-11"}
    assert refused(await world.prepare()) == ("SKATTEKONTO_PAYMENT_ALREADY_IN_PAYMENT", details)

    # Approved but already claimed for signing is in payment too.
    batch = (await world.row(await world.waiting("submitted")))["batch_id"]
    await world.change("payment_orders", signed, {"status": "approved", "batch_id": batch, "provider_payment_id": None, "submitted_at": None})
    assert refused(await world.prepare())[0] == "SKATTEKONTO_PAYMENT_ALREADY_IN_PAYMENT"
    assert await world.orders() == []

    await world.change("payment_orders", signed, {"status": "cancelled"})
    world.refusing("create_skattekonto_payment_order", "already_in_payment", {})
    assert refused(await world.prepare())[0] == "SKATTEKONTO_PAYMENT_ALREADY_IN_PAYMENT"

  async def test_is_closed_without_a_payments_provider_and_in_a_sandbox_company(self, world: SkattekontoWorld) -> None:
    async def none(_company_id: Any) -> None:
      return None

    with world.monkeypatch.context() as patch:
      patch.setattr(initiation_provider, "get_payment_initiation_provider", none)
      assert refused(await world.prepare()) == ("PAYMENTS_UNAVAILABLE", {"reason": "no_provider"})
    await world.settings(is_sandbox=True)
    assert refused(await world.prepare()) == ("PAYMENTS_UNAVAILABLE", {"reason": "sandbox"})
    assert await world.written() == (0, 0)

  async def test_refuses_an_account_that_cannot_pay_through_the_bank(self, world: SkattekontoWorld) -> None:
    await world.change("cash_accounts", world.account, {"currency": "EUR"})
    assert refused(await world.prepare()) == ("PAYMENT_ORDERS_ACCOUNT_NOT_PAYABLE", {"reason": "not_sek"})
