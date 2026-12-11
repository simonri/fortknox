"""Port of tests/pg/company-package-choices.pg.test.ts: a company's package choice and who decided it (migration
20261016200400). set_company_package_choice writes the company_capability_config row `package:<id>` with source,
approver and credential, refuses a member who is not an owner or admin, switches a package off whatever is still open
in it (it winds down: 20261016230000), writes the audit_log row behandlingshistorik reads, and writes nothing for a
choice equal to the stored one. package_usage answers every switchable package in one call.

- needs_stub (7 cases): the RPCs are python_service and their callers are agent's (src/lib/operations/packages.ts,
  src/lib/suggestions/*), so the cases run against the stubs api.agent.service.set_company_package_choice,
  package_usage and package_open_obligations (DECISIONS tenancy.tests.02).
- dropped (1 case): "is the service role's alone" asserted that the authenticated role lacks EXECUTE on both
  functions. Fortknox has no client database role and no SQL function to grant (PLAN 4.1 step 4, DECISIONS
  platform.tests.01); the Python services are reached only through agent's server-side callers.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.agent.service import package_open_obligations, package_usage, set_company_package_choice
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_user, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def set_choice(
  session: AsyncSession,
  *,
  company_id: UUID,
  package_id: str,
  enabled: bool,
  decided_by: UUID,
  source: str = "suggestion",
  actor_type: str | None = "user",
  actor_label: str | None = None,
  pending_operation_id: UUID | None = None,
) -> dict[str, Any]:
  return await set_company_package_choice(
    session,
    company_id,
    package_id,
    enabled,
    source,
    decided_by,
    actor_type=actor_type,
    actor_label=actor_label,
    pending_operation_id=pending_operation_id,
  )


async def choice_row(session: AsyncSession, company_id: UUID, package_id: str) -> dict[str, Any] | None:
  row = (
    (
      await session.execute(
        text("""
          SELECT enabled, source, decided_by, decided_actor_type, decided_actor_label, decided_at, pending_operation_id
            FROM company_capability_config WHERE company_id = :c AND capability_key = :k
        """),
        {"c": company_id, "k": f"package:{package_id}"},
      )
    )
    .mappings()
    .one_or_none()
  )
  return dict(row) if row is not None else None


async def audit_rows(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT action, actor_type, actor_label, user_id, old_state, new_state, description FROM audit_log
       WHERE company_id = :c AND table_name = 'company_capability_config' ORDER BY created_at, xmin::text::bigint, id
    """),
    {"c": company_id},
  )
  return [dict(r) for r in rows.mappings()]


@pytest_asyncio.fixture
async def seeded(session: AsyncSession) -> Seeded:
  return await seed_company(session)


@pytest.mark.needs_stub("api.agent.service.set_company_package_choice")
class TestSetCompanyPackageChoice:
  async def test_switches_a_package_on_for_an_owner_and_records_who_decided_with_an_audit_row(self, session: AsyncSession, seeded: Seeded) -> None:
    op_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO pending_operations (id, user_id, company_id, operation_type, title, actor_type, actor_label, risk_level)
        VALUES (:id, :u, :c, 'enable_package', 'Slå på Lön?', 'system', 'Accounted', 'low')
      """),
      {"id": op_id, "u": seeded.user_id, "c": seeded.company_id},
    )
    result = await set_choice(
      session,
      company_id=seeded.company_id,
      package_id="payroll",
      enabled=True,
      decided_by=seeded.user_id,
      actor_type="api_key",
      actor_label="Claude",
      pending_operation_id=op_id,
    )
    assert result | {"ok": True, "unchanged": False, "enabled": True, "previous_enabled": None} == result

    row = await choice_row(session, seeded.company_id, "payroll")
    assert row is not None
    assert {k: row[k] for k in ("enabled", "source", "decided_by", "decided_actor_type", "decided_actor_label", "pending_operation_id")} == {
      "enabled": True,
      "source": "suggestion",
      "decided_by": seeded.user_id,
      "decided_actor_type": "api_key",
      "decided_actor_label": "Claude",
      "pending_operation_id": op_id,
    }
    assert row["decided_at"] is not None

    audit = await audit_rows(session, seeded.company_id)
    assert len(audit) == 1
    assert (audit[0]["action"], audit[0]["actor_type"], audit[0]["actor_label"], audit[0]["user_id"], audit[0]["old_state"]) == (
      "INSERT",
      "api_key",
      "Claude",
      seeded.user_id,
      None,
    )
    assert audit[0]["new_state"] | {"capability_key": "package:payroll", "enabled": True, "source": "suggestion"} == audit[0]["new_state"]

  async def test_writes_nothing_for_a_choice_equal_to_the_stored_one(self, session: AsyncSession, seeded: Seeded) -> None:
    await set_choice(session, company_id=seeded.company_id, package_id="assets", enabled=True, decided_by=seeded.user_id)
    again = await set_choice(session, company_id=seeded.company_id, package_id="assets", enabled=True, decided_by=seeded.user_id)
    assert (again["ok"], again["unchanged"]) == (True, True)
    assert len(await audit_rows(session, seeded.company_id)) == 1

  async def test_refuses_a_member_who_is_not_an_owner_or_admin_and_a_package_that_cannot_be_switched(self, session: AsyncSession, seeded: Seeded) -> None:
    member_id = await insert_user(session)
    await insert_company_member(session, seeded.company_id, member_id, "member")
    assert await set_choice(session, company_id=seeded.company_id, package_id="payroll", enabled=True, decided_by=member_id) == {
      "ok": False,
      "code": "PACKAGE_SWITCH_ADMIN_REQUIRED",
    }
    assert await set_choice(session, company_id=seeded.company_id, package_id="bookkeeping", enabled=False, decided_by=seeded.user_id) == {
      "ok": False,
      "code": "PACKAGE_NOT_SWITCHABLE",
    }
    assert await choice_row(session, seeded.company_id, "payroll") is None
    assert await audit_rows(session, seeded.company_id) == []

  async def test_accepts_an_admin(self, session: AsyncSession, seeded: Seeded) -> None:
    admin_id = await insert_user(session)
    await insert_company_member(session, seeded.company_id, admin_id, "admin")
    result = await set_choice(session, company_id=seeded.company_id, package_id="expenses", enabled=True, decided_by=admin_id)
    assert result["ok"] is True

  async def test_switches_a_package_off_while_something_is_still_open_in_it_and_back_on(self, session: AsyncSession, seeded: Seeded) -> None:
    await session.execute(
      text("""
        INSERT INTO employees (id, company_id, user_id, first_name, last_name, personnummer, personnummer_last4, employment_start)
        VALUES (:id, :c, :u, 'Anna', 'Andersson', 'sealed', '1234', '2026-01-01')
      """),
      {"id": uuid4(), "c": seeded.company_id, "u": seeded.user_id},
    )
    # An active employee is something package_open_obligations names; it no longer stops the switch.
    off = await set_choice(session, company_id=seeded.company_id, package_id="payroll", enabled=False, decided_by=seeded.user_id, source="company")
    assert (off["ok"], off["enabled"]) == (True, False)
    assert "code" not in off
    row = await choice_row(session, seeded.company_id, "payroll")
    assert row is not None and (row["enabled"], row["source"]) == (False, "company")

    on = await set_choice(session, company_id=seeded.company_id, package_id="payroll", enabled=True, decided_by=seeded.user_id)
    assert (on["ok"], on["enabled"], on["previous_enabled"]) == (True, True, False)
    audit = await audit_rows(session, seeded.company_id)
    assert [r["action"] for r in audit] == ["INSERT", "UPDATE"]
    assert audit[1]["old_state"]["enabled"] is False
    assert audit[1]["new_state"]["enabled"] is True

  async def test_records_an_actor_type_outside_audit_logs_list_as_the_user(self, session: AsyncSession, seeded: Seeded) -> None:
    result = await set_choice(session, company_id=seeded.company_id, package_id="bank", enabled=True, decided_by=seeded.user_id, actor_type="robot")
    assert result["ok"] is True
    assert (await audit_rows(session, seeded.company_id))[0]["actor_type"] == "user"


class TestPackageUsage:
  @pytest.mark.needs_stub("api.agent.service.package_usage")
  @pytest.mark.needs_stub("api.agent.service.package_open_obligations")
  async def test_names_the_open_work_per_package_and_answers_every_switchable_package_once(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await session.execute(
      text("""
        INSERT INTO assets (company_id, user_id, name, category, acquisition_date, acquisition_cost, useful_life_months,
                            bas_asset_account, bas_accumulated_account, bas_expense_account)
        VALUES (:c, :u, 'Dator', 'computer', '2026-01-10', 20000, 36, '1250', '1259', '7832')
      """),
      {"c": s.company_id, "u": s.user_id},
    )
    since = await scalar(session, "SELECT now() - interval '6 months'")
    usage = sorted(await package_usage(session, s.company_id, since), key=lambda r: r["package_id"])
    assert [r["package_id"] for r in usage] == [
      "assets",
      "bank",
      "customer-invoices",
      "expenses",
      "payroll",
      "pos-and-webshop",
      "receipts-and-documents",
      "supplier-invoices-and-payments",
    ]
    assets = next(r for r in usage if r["package_id"] == "assets")
    assert assets == {"package_id": "assets", "used_since": True, "open_obligations": ["active_assets"]}
    for row in usage:
      if row["package_id"] != "assets":
        assert (row["used_since"], row["open_obligations"]) == (False, [])

    assert await package_open_obligations(session, s.company_id, "bookkeeping") == ["not_switchable"]
