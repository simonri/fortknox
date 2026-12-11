"""Port of tests/pg/package-winding-down.pg.test.ts: winding down against real Postgres (migration 20261016230000 and
the obligation probes, src/lib/modules/obligations.ts).

- set_company_package_choice switches a package off whatever is still open in it; the capabilities then read
  winding_down with the open obligations named, and off once they are settled;
- every probe's query runs on the real schema: an empty company has no obligation in any package;
- the start gate reads the switch for a member (the session doors, here in the member's company_scope) and with no
  member session (v1, MCP, approvals: the service role in Accounted).

The TS ran supabase-js over a PostgREST shim (postgrest-over-pg.ts) and asserted the shim answered every request; the
Python doors read the database through the session, so that afterEach check has no counterpart. Every case needs
tenancy's ports, which are stubs today: set_company_package_choice (api.companies.package_choice), loadCompanyCapabilities
and loadOpenObligations (api.companies.module_capabilities), PACKAGES (api.companies.packages) and packageStartRefusal
(api.companies.package_gate); the cases are needs_stub.
"""

from uuid import UUID, uuid4

import pytest
from api.companies.module_capabilities import load_open_obligations
from api.companies.modules.capabilities import load_company_capabilities
from api.companies.modules.package_gate import package_start_refusal
from api.companies.package_choice import set_company_package_choice
from api.companies.packages import packages
from api.companies.scoping import company_scope
from api.tests.fixtures.pg import seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def switch_package(session: AsyncSession, company_id: UUID, user_id: UUID, package_id: str, enabled: bool) -> dict[str, object]:
  return await set_company_package_choice(session, company_id, package_id, enabled, "company", user_id)


async def package(session: AsyncSession, company_id: UUID, package_id: str) -> dict[str, object]:
  capabilities = await load_company_capabilities(session, company_id)
  assert capabilities is not None
  return next(p for p in capabilities["packages"] if p["id"] == package_id)


class TestWindingDown:
  @pytest.mark.needs_stub("api.companies.package_choice.set_company_package_choice")
  async def test_switches_lon_off_with_a_salary_run_still_open_winding_down_until_the_run_is_gone_then_off(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    run_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date, status)
        VALUES (:id, :c, :u, 2026, 10, '2026-10-25', 'draft')
      """),
      {"id": run_id, "c": s.company_id, "u": s.user_id},
    )

    result = await switch_package(session, s.company_id, s.user_id, "payroll", False)
    assert {k: result.get(k) for k in ("ok", "unchanged", "enabled")} == {"ok": True, "unchanged": False, "enabled": False}
    assert "code" not in result or result["code"] is None

    winding = await package(session, s.company_id, "payroll")
    assert winding["availability"] == "winding_down"
    assert winding["reasons"] == ["turned_off_by_company", "open_obligations"]
    assert winding["open_obligations"] == ["open_salary_runs"]

    await session.execute(text("DELETE FROM salary_runs WHERE id = :id"), {"id": run_id})
    settled = await package(session, s.company_id, "payroll")
    assert settled["availability"] == "off"
    assert settled["open_obligations"] == []

    audit = (
      (await session.execute(text("SELECT description FROM audit_log WHERE company_id = :c AND table_name = 'company_capability_config'"), {"c": s.company_id}))
      .scalars()
      .all()
    )
    assert audit == ["Switched package off: payroll"]

  @pytest.mark.needs_stub("api.companies.module_capabilities.load_open_obligations")
  async def test_runs_every_probe_on_the_real_schema_an_empty_company_owes_nothing_in_any_package(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    every = packages()
    open_ = await load_open_obligations(session, s.company_id, [p["id"] for p in every])
    for p in every:
      if p["switchable"]:
        assert open_[p["id"]] == [], p["id"]


class TestThePackageStartGate:
  @pytest.mark.needs_stub("api.companies.package_gate.package_start_refusal")
  async def test_reads_the_switch_with_no_member_session_and_as_a_member(self, session: AsyncSession) -> None:
    s = await seed_company(session)

    assert await package_start_refusal(session, s.company_id, "assets") is None
    async with company_scope(session, s.user_id, s.company_id):
      assert await package_start_refusal(session, s.company_id, "assets") is None

    await switch_package(session, s.company_id, s.user_id, "assets", False)
    expected = {"package_id": "assets", "reason": "turned_off_by_company", "resolution": "Slå på Inventarier under Anpassa."}
    refusal = await package_start_refusal(session, s.company_id, "assets")
    assert refusal is not None and refusal.code == "PACKAGE_OFF"
    assert {k: refusal.details[k] for k in expected} == expected
    async with company_scope(session, s.user_id, s.company_id):
      refusal = await package_start_refusal(session, s.company_id, "assets")
    assert refusal is not None and refusal.code == "PACKAGE_OFF"
    assert {k: refusal.details[k] for k in expected} == expected

    await switch_package(session, s.company_id, s.user_id, "assets", True)
    async with company_scope(session, s.user_id, s.company_id):
      assert await package_start_refusal(session, s.company_id, "assets") is None

  @pytest.mark.needs_stub("api.companies.package_gate.package_start_refusal")
  async def test_refuses_a_start_the_profile_leaves_off_for_a_member(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await session.execute(text("UPDATE companies SET profile_id = 'limited-company-no-employees', profile_version = 1 WHERE id = :id"), {"id": s.company_id})
    async with company_scope(session, s.user_id, s.company_id):
      refusal = await package_start_refusal(session, s.company_id, "payroll")
      assert refusal is not None and refusal.details["reason"] == "off_in_profile"
      assert await package_start_refusal(session, s.company_id, "customer-invoices") is None
