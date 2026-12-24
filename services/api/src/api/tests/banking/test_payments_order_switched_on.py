"""Port of src/lib/payments/orders/__tests__/switched-on.test.ts: the pilot switch, and who may pay through the bank. The plan is the
company's own capability grants, not a mocked has_capability; the cases where the plan must not be asked replace it with a failure."""

from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies import capabilities
from api.models.user import User
from api.settings import Environment, settings
from api.tests.banking.payment_provider_fake import Provider
from api.tests.banking.ingest_world import IngestLog
from api.transactions.operation_context import OperationContext
from api.transactions.payments.initiation_provider import register_payment_initiation_provider, reset_payment_initiation_providers
from api.transactions.payments.order_pilot import payments_pilot
from api.transactions.payments.order_switched_on import open_payments_door
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture(autouse=True)
def hosted(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
  """The hosted service with the paywall on, no pilot and no provider."""
  monkeypatch.setattr(settings, "ENV", Environment.testing)
  for name in ("SELF_HOSTED", "FORCE_PAYWALL", "DISABLE_PAYWALL", "OPENPAYMENTS_COMPANY_IDS"):
    monkeypatch.setattr(settings, name, "")
  reset_payment_initiation_providers()
  yield
  reset_payment_initiation_providers()


@pytest.fixture
def ctx(session: AsyncSession, company: UUID, user: User) -> OperationContext:
  return OperationContext(session=session, company_id=company, user_id=user.id, log=IngestLog([]))  # type: ignore[arg-type]


@pytest.fixture
def plan_never_asked(monkeypatch: pytest.MonkeyPatch) -> None:
  async def asked(*_: Any, **__: Any) -> bool:
    pytest.fail("the plan was asked")

  monkeypatch.setattr(capabilities, "has_capability", asked)


class TestPaymentsPilot:
  def test_is_no_pilot_when_unset_or_empty_everyone_with_a_star_and_exactly_the_listed_companies_otherwise(self) -> None:
    for unset in (None, "", "  ", " , "):
      assert payments_pilot(unset) is None
    assert payments_pilot("*") == "all"
    assert payments_pilot("co-2, co-1 ,co-3") == {"co-1", "co-2", "co-3"}


@pytest.mark.asyncio
class TestOpenPaymentsDoor:
  @pytest.mark.usefixtures("plan_never_asked")
  async def test_is_closed_without_a_registered_provider_whatever_the_plan(self, ctx: OperationContext) -> None:
    assert await open_payments_door(ctx) == {"ok": False, "reason": "no_provider"}

  async def test_opens_for_a_company_on_a_paid_plan_never_the_seeded_trial_and_closes_for_one_without(self, ctx: OperationContext) -> None:
    provider = Provider()
    register_payment_initiation_provider(provider)
    grants = ctx.session
    await grants.execute(text("DELETE FROM capability_grants WHERE company_id = :c"), {"c": ctx.company_id})
    assert await open_payments_door(ctx) == {"ok": False, "reason": "subscription"}

    # Paid grants only: each payment carries a cost, so a cardless trial does not pay through the bank.
    grant = text("INSERT INTO capability_grants (company_id, capability_key, source, expires_at) VALUES (:c, 'bank_sync', :s, now() + interval '1 day')")
    await grants.execute(grant, {"c": ctx.company_id, "s": "trial"})
    assert await open_payments_door(ctx) == {"ok": False, "reason": "subscription"}

    await grants.execute(grant, {"c": ctx.company_id, "s": "stripe"})
    door = await open_payments_door(ctx)
    assert door["ok"]
    assert door["provider"] is provider

  @pytest.mark.usefixtures("plan_never_asked")
  async def test_during_a_pilot_opens_only_for_the_listed_companies_and_never_asks_the_plan(
    self, ctx: OperationContext, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    register_payment_initiation_provider(Provider())
    monkeypatch.setattr(settings, "OPENPAYMENTS_COMPANY_IDS", f"other, {ctx.company_id}")
    assert (await open_payments_door(ctx))["ok"]
    monkeypatch.setattr(settings, "OPENPAYMENTS_COMPANY_IDS", f"other, {uuid4()}")
    assert await open_payments_door(ctx) == {"ok": False, "reason": "not_in_pilot"}

  @pytest.mark.usefixtures("plan_never_asked")
  async def test_with_a_star_opens_for_everyone_without_asking_the_plan(self, ctx: OperationContext, monkeypatch: pytest.MonkeyPatch) -> None:
    register_payment_initiation_provider(Provider())
    monkeypatch.setattr(settings, "OPENPAYMENTS_COMPANY_IDS", "*")
    assert (await open_payments_door(ctx))["ok"]
