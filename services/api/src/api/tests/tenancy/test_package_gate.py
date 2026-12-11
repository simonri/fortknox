"""Port of src/lib/modules/__tests__/package-gate.test.ts at the f55bc8614 pin (5 cases, 5 ported).

The TS answered company_capability_config and companies from a Supabase mock; here the rows live in the test database.
The mock's call record is a spy on session.execute, and a table's `{error}` is that read raising.
"""

import re
from typing import Any
from uuid import UUID

import pytest
from api.companies.modules.package_gate import package_off_refusal, package_off_tool_error, package_start_refusal
from api.tests.fixtures.pg import seed_company
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession


async def company(session: AsyncSession, *, config: dict[str, bool] | None = None, profile: tuple[str, int] | None = None) -> UUID:
  seeded = await seed_company(session)
  await session.execute(text("DELETE FROM company_capability_config WHERE company_id = :c"), {"c": seeded.company_id})
  for key, enabled in (config or {}).items():
    await session.execute(
      text("INSERT INTO company_capability_config (company_id, capability_key, enabled) VALUES (:c, :k, :e)"),
      {"c": seeded.company_id, "k": key, "e": enabled},
    )
  if profile is not None:
    await session.execute(
      text("UPDATE companies SET profile_id = :p, profile_version = :v WHERE id = :c"),
      {"c": seeded.company_id, "p": profile[0], "v": profile[1]},
    )
  return seeded.company_id


@pytest.mark.asyncio
class TestPackageStartRefusal:
  async def test_lets_a_start_through_for_a_package_that_is_on_every_company_without_a_profile_or_a_switch(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company_id = await company(session)
    calls: list[tuple[str, dict[str, Any]]] = []
    real_execute = session.execute

    async def execute(statement: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
      calls.append((str(statement), dict(params or {})))
      return await real_execute(statement, params, *args, **kwargs)

    monkeypatch.setattr(session, "execute", execute)
    assert await package_start_refusal(session, company_id, "payroll") is None
    # One key, the package's own, for the company.
    config_reads = [params for sql, params in calls if "company_capability_config" in sql]
    assert config_reads == [{"c": str(company_id), "k": "package:payroll"}]

  async def test_refuses_with_package_off_the_package_named_when_the_company_switched_it_off(self, session: AsyncSession) -> None:
    company_id = await company(session, config={"package:payroll": False})
    refusal = await package_start_refusal(session, company_id, "payroll")
    assert refusal is not None
    assert refusal.code == "PACKAGE_OFF"
    assert refusal.package_id == "payroll"
    assert refusal.status == 409
    assert refusal.details == {
      "package_id": "payroll",
      "package_name": "Lön",
      "reason": "turned_off_by_company",
      "resolution": "Slå på Lön under Anpassa.",
    }
    assert refusal.message_sv == (
      "Paketet Lön är avstängt för företaget, så inget nytt kan startas där. Det som redan är öppet fungerar som vanligt. Slå på Lön under Anpassa."
    )
    assert re.search(r"gnubok_enable_package", refusal.message_en)

  async def test_refuses_when_the_profile_leaves_the_package_off_and_the_company_made_no_choice_and_not_once_it_chose_on(self, session: AsyncSession) -> None:
    profile_off = await company(session, profile=("limited-company-no-employees", 1))
    refusal = await package_start_refusal(session, profile_off, "assets")
    assert refusal is not None
    assert refusal.details["reason"] == "off_in_profile"

    chosen_on = await company(session, config={"package:assets": True}, profile=("limited-company-no-employees", 1))
    assert await package_start_refusal(session, chosen_on, "assets") is None

  async def test_lets_the_start_through_when_the_switch_cannot_be_read(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company_id = await company(session, config={"package:expenses": False})
    real_execute = session.execute

    async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
      if "company_capability_config" in str(statement):
        raise OperationalError("SELECT", {}, Exception("down"))
      return await real_execute(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", execute)
    assert await package_start_refusal(session, company_id, "expenses") is None
    # The caller's transaction is still usable.
    assert (await session.execute(text("SELECT 1"))).scalar_one() == 1


class TestPackageOffToolError:
  def test_is_the_mcp_error_envelope_with_the_switch_to_stage_as_its_remediation(self) -> None:
    body = package_off_tool_error(package_off_refusal("pos-and-webshop", "turned_off_by_company"))
    error = body["error"]
    assert error["code"] == "PACKAGE_OFF"
    assert error["retryable"] is False
    assert error["remediation"]["tool"] == "gnubok_enable_package"
    assert error["remediation"]["args"] == {"package_id": "pos-and-webshop"}
    assert re.search(r"Slå på Kassa och webbshop under Anpassa\.$", error["message_sv"])
