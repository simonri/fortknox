"""Fortknox is free (docs/port/RULINGS.md 17): every company holds every paid capability and nothing is metered."""

from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.billing import service as billing
from api.companies import capabilities
from api.companies.entitlement_keys import CAPABILITY, PAID_CAPABILITIES
from api.settings import Settings, settings
from api.tests.tenancy.test_capabilities import bare_company, disable
from api.transactions.payments.usage import BANK_PAYMENTS_SAFETY_CEILING, allowance_of
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

KEY = CAPABILITY.skatteverket


@pytest.fixture(autouse=True)
def free(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "EVERYTHING_FREE", True)
  for name in ("SELF_HOSTED", "FORCE_PAYWALL", "DISABLE_PAYWALL"):
    monkeypatch.setattr(settings, name, "")


@pytest_asyncio.fixture
async def company(session: AsyncSession) -> UUID:
  """A company without a single grant: no trial, no subscription."""
  return await bare_company(session)


@pytest.mark.asyncio
class TestCapabilities:
  def test_free_is_the_default(self) -> None:
    assert Settings.model_fields["EVERYTHING_FREE"].default is True

  async def test_a_company_without_grants_holds_every_paid_capability(self, session: AsyncSession, company: UUID) -> None:
    for key in PAID_CAPABILITIES:
      assert await capabilities.has_capability(session, company, key, exclude_trial=True), key
      assert await capabilities.require_capability(session, company, key) is None
    assert await capabilities.get_company_ids_with_capability(session, [str(company)], KEY, exclude_trial=True) == {str(company)}
    assert (await capabilities.read_capability_axes(session, company, [KEY])).entitled == {KEY}

  async def test_the_company_context_shows_no_trial(self, session: AsyncSession, company: UUID) -> None:
    result = await capabilities.get_company_entitlements(session, company)
    assert result.capabilities == list(PAID_CAPABILITIES)
    assert (result.entitlement_state, result.trial_ends_at, result.trial_expired_at) == ("paid", None, None)
    assert result.multi_user.state == "entitled"

  async def test_a_module_the_company_switched_off_stays_off(self, session: AsyncSession, company: UUID) -> None:
    await disable(session, company, KEY)
    assert not await capabilities.has_capability(session, company, KEY)
    assert await capabilities.get_company_ids_with_capability(session, [str(company)], KEY) == set()
    result = await capabilities.get_company_entitlements(session, company)
    assert KEY not in result.capabilities
    assert KEY in result.entitled_capabilities
    assert result.disabled_config_keys == [KEY]

  async def test_a_deleted_company_holds_nothing_in_a_cron_work_list(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": company})
    assert await capabilities.get_company_ids_with_capability(session, [str(company)], KEY) == set()

  @pytest.mark.parametrize("flag", ["SELF_HOSTED", "FORCE_PAYWALL"])
  async def test_a_self_host_and_a_forced_paywall_keep_the_gate(self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch, flag: str) -> None:
    monkeypatch.setattr(settings, flag, "true")
    assert not await capabilities.has_capability(session, company, KEY)


class TestUsage:
  @pytest.mark.asyncio
  async def test_nothing_is_billed_or_refused(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "USAGE_BILLING_KINDS", "*")
    assert billing.billed_usage_kinds() == set()
    for kind in billing.USAGE_KINDS:
      assert await billing.usage_gate_refusal(session, uuid4(), kind, requested=1000) is None
    assert await billing.bank_accounts_selection_refusal(session, uuid4(), uuid4(), []) is None

  def test_bank_payments_stop_only_at_the_safety_ceiling_or_an_operators_number(self) -> None:
    assert allowance_of(None).included == BANK_PAYMENTS_SAFETY_CEILING
    assert allowance_of({"monthly_payments": 3, "purchased_packs": 0}).included == 3
