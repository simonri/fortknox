"""Port of src/lib/invoices/__tests__/peppol-plan-rule.test.ts (12 cases): the plan rule over real peppol_access,
company_settings and capability_grants rows. The TS mocked getCompanyIdsWithCapability and read the update calls; here a
company pays through a manual grant and the rows the rule left are read back."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from api.companies import capabilities
from api.companies.capabilities import CapabilityResolutionError
from api.invoices import peppol_plan_rule
from api.invoices.peppol_plan_rule import (
  PEPPOL_MONTHLY_SENDS,
  PEPPOL_PLAN_RULE_ACTOR,
  PeppolPlanRuleResult,
  apply_peppol_plan_rule,
  peppol_company_pays,
  peppol_paid_company_ids,
)
from api.models.user import User
from api.tests.invoicing.conftest import upsert_settings
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)
BEFORE = datetime(2026, 9, 7, 10, 0, tzinfo=UTC)


async def ab(session: AsyncSession, user: User, *, pays: bool, **settings: Any) -> UUID:
  """ab(): a company that can be a participant, on a paid plan or not."""
  company = await make_company(session, user)
  await upsert_settings(
    session,
    company,
    user.id,
    **{"org_number": "556677-8899", "company_name": "Bolag AB", "city": "Stockholm", "country": "SE", "entity_type": "aktiebolag", **settings},
  )
  if pays:
    await session.execute(
      text("INSERT INTO capability_grants (company_id, capability_key, source) VALUES (:c, 'email_send', 'manual')"),
      {"c": company},
    )
  return company


async def request(session: AsyncSession, company: UUID, **extra: Any) -> None:
  values = {"status": "requested", "max_sends": None, "receive_enabled": False, "request_note": None, "enabled_at": None, "disabled_at": None, **extra}
  await session.execute(
    text(f"INSERT INTO peppol_access (company_id, {', '.join(values)}) VALUES (:company_id, {', '.join(f':{k}' for k in values)})"),
    {"company_id": company, **values},
  )


async def row(session: AsyncSession, company: UUID) -> dict[str, Any]:
  result = await session.execute(
    text("SELECT status, max_sends, receive_enabled, request_note, enabled_at, enabled_by, disabled_at FROM peppol_access WHERE company_id = :c"),
    {"c": company},
  )
  return dict(result.mappings().one())


class TestPeppolPaidCompanyIds:
  async def test_asks_for_a_paid_grant_of_the_plan_key_the_seeded_trial_left_out(self, session: AsyncSession, user: User) -> None:
    paying = await ab(session, user, pays=True)
    trial = await ab(session, user, pays=False)
    await session.execute(text("DELETE FROM capability_grants WHERE company_id = :c"), {"c": trial})
    await session.execute(
      text("INSERT INTO capability_grants (company_id, capability_key, source, expires_at) VALUES (:c, 'email_send', 'trial', now() + interval '1 day')"),
      {"c": trial},
    )
    assert await peppol_paid_company_ids(session, [paying, trial]) == {str(paying)}
    assert await peppol_company_pays(session, paying) is True
    assert await peppol_company_pays(session, trial) is False


class TestApplyPeppolPlanRule:
  async def test_switches_on_a_paying_company_that_asked_sending_at_the_monthly_cap_receiving_as_it_chose(self, session: AsyncSession, user: User) -> None:
    send_only, receiver, disabled = [await ab(session, user, pays=True) for _ in range(3)]
    await request(session, send_only)
    await request(session, receiver, receive_enabled=True)
    # A row the operators disabled is never touched.
    await request(session, disabled, status="disabled", disabled_at=BEFORE)

    result = await apply_peppol_plan_rule(session, now=NOW)

    assert (sorted(result.enabled), result.paused, result.failed) == (sorted([str(send_only), str(receiver)]), [], [])
    switched_on = {
      "status": "enabled",
      "max_sends": PEPPOL_MONTHLY_SENDS,
      "request_note": None,
      "enabled_at": NOW,
      "enabled_by": PEPPOL_PLAN_RULE_ACTOR,
      "disabled_at": None,
    }
    assert await row(session, send_only) == {**switched_on, "receive_enabled": False}
    assert await row(session, receiver) == {**switched_on, "receive_enabled": True}
    assert (await row(session, disabled))["status"] == "disabled"

  async def test_reads_the_receiving_choice_of_a_request_made_before_it_had_a_column(self, session: AsyncSession, user: User) -> None:
    old = await ab(session, user, pays=True)
    await request(session, old, request_note="[vill ta emot e-fakturor] Vi fakturerar kommuner")
    await apply_peppol_plan_rule(session, now=NOW)
    after = await row(session, old)
    assert (after["status"], after["receive_enabled"]) == ("enabled", True)

  async def test_leaves_a_request_alone_while_the_company_does_not_pay(self, session: AsyncSession, user: User) -> None:
    free = await ab(session, user, pays=False)
    await request(session, free)
    before = await row(session, free)
    assert await apply_peppol_plan_rule(session, now=NOW) == PeppolPlanRuleResult()
    assert await row(session, free) == before

  async def test_never_switches_on_a_company_that_cannot_be_a_participant_or_the_demo_company_even_when_it_pays(
    self, session: AsyncSession, user: User
  ) -> None:
    sole_trader = await ab(session, user, pays=True, entity_type="enskild_firma", org_number="800101-1234")
    sandbox = await ab(session, user, pays=True, is_sandbox=True)
    for company in (sole_trader, sandbox):
      await request(session, company)
    assert (await apply_peppol_plan_rule(session, now=NOW)).enabled == []
    assert [(await row(session, company))["status"] for company in (sole_trader, sandbox)] == ["requested", "requested"]

  async def test_pauses_a_company_whose_plan_ended_back_to_requested_with_the_pause_stamped_nothing_else_changed(
    self, session: AsyncSession, user: User
  ) -> None:
    lapsed = await ab(session, user, pays=False)
    paying = await ab(session, user, pays=True)
    await request(session, lapsed, status="enabled", max_sends=10, receive_enabled=True, enabled_at=BEFORE)
    await request(session, paying, status="enabled", max_sends=10, enabled_at=BEFORE)
    before = [await row(session, company) for company in (lapsed, paying)]

    assert await apply_peppol_plan_rule(session, now=NOW) == PeppolPlanRuleResult(paused=[str(lapsed)])

    assert await row(session, lapsed) == {**before[0], "status": "requested", "disabled_at": NOW}
    assert await row(session, paying) == before[1]

  async def test_brings_a_paused_company_back_with_the_cap_and_receiving_choice_it_had(self, session: AsyncSession, user: User) -> None:
    back = await ab(session, user, pays=True)
    await request(session, back, receive_enabled=True, enabled_at=BEFORE, disabled_at=BEFORE)
    await apply_peppol_plan_rule(session, now=NOW)
    after = await row(session, back)
    # An operator's unlimited cap (null) survives the pause.
    assert (after["status"], after["receive_enabled"], after["max_sends"], after["disabled_at"]) == ("enabled", True, None, None)

  async def test_keeps_a_returning_send_only_row_send_only_whatever_the_old_note_says(self, session: AsyncSession, user: User) -> None:
    send_only = await ab(session, user, pays=True)
    await request(session, send_only, request_note="[vill ta emot e-fakturor]", enabled_at=BEFORE)
    await apply_peppol_plan_rule(session, now=NOW)
    after = await row(session, send_only)
    assert (after["status"], after["receive_enabled"]) == ("enabled", False)

  async def test_reports_a_failed_write_and_goes_on_with_the_rest(self, session: AsyncSession, user: User) -> None:
    a, b = sorted([await ab(session, user, pays=True), await ab(session, user, pays=True)])
    for company in (a, b):
      await request(session, company)
    # The database refuses the write to `a`, the first of the two.
    await session.execute(
      text(f"""
        CREATE FUNCTION pg_temp.refuse_a() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN IF NEW.company_id = '{a}' THEN RAISE EXCEPTION 'boom'; END IF; RETURN NEW; END $$
      """)
    )
    await session.execute(text("CREATE TRIGGER refuse_a BEFORE UPDATE ON peppol_access FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse_a()"))
    result = await apply_peppol_plan_rule(session, now=NOW)
    assert result == PeppolPlanRuleResult(enabled=[str(b)], failed=[{"company_id": str(a), "reason": "boom"}])
    assert [(await row(session, company))["status"] for company in (a, b)] == ["requested", "enabled"]

  async def test_does_not_count_a_row_another_writer_changed_first(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    raced = await ab(session, user, pays=True)
    await request(session, raced)
    real = peppol_plan_rule._participant_company_ids

    async def raced_read(session: AsyncSession, company_ids: list[str]) -> set[str]:
      await session.execute(text("UPDATE peppol_access SET status = 'disabled', disabled_at = now() WHERE company_id = :c"), {"c": raced})
      return await real(session, company_ids)

    monkeypatch.setattr(peppol_plan_rule, "_participant_company_ids", raced_read)
    assert await apply_peppol_plan_rule(session, now=NOW) == PeppolPlanRuleResult()
    assert (await row(session, raced))["status"] == "disabled"

  async def test_reads_only_the_companies_asked_about_when_given_ids(self, session: AsyncSession, user: User) -> None:
    one, other = [await ab(session, user, pays=True) for _ in range(2)]
    for company in (one, other):
      await request(session, company)
    assert await apply_peppol_plan_rule(session, company_ids=[one]) == PeppolPlanRuleResult(enabled=[str(one)])
    assert (await row(session, other))["status"] == "requested"

  async def test_throws_when_it_cannot_tell_who_pays_so_nobody_is_paused_on_a_failed_read(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    x = await ab(session, user, pays=False)
    await request(session, x, status="enabled", enabled_at=BEFORE)

    async def failing(*_args: Any, **_kwargs: Any) -> set[str]:
      raise CapabilityResolutionError("Failed to resolve capability company scopes: timeout")

    monkeypatch.setattr(capabilities, "get_company_ids_with_capability", failing)
    with pytest.raises(CapabilityResolutionError, match="timeout"):
      await apply_peppol_plan_rule(session)
    assert (await row(session, x))["status"] == "enabled"
