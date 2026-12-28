"""Port of src/extensions/general/skatteverket/__tests__/audit.test.ts.

Not here: the insert without auth_mode before the column reaches the database. Fortknox migrates before it deploys, so the column is
always there."""

from typing import Any
from uuid import uuid4

import pytest
from api.common.logger import create_test_logger
from api.skatteverket import audit
from api.skatteverket.api_client import SYSTEM_AUTH, SkvAuth, audit_user_id_for
from api.skatteverket.audit import SkvAuditActor, write_skatteverket_audit
from api.tests.banking.ingest_world import statements
from api.tests.skatteverket.world import World

pytestmark = pytest.mark.asyncio


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  sink: list[Any] = []
  monkeypatch.setattr(audit, "log", create_test_logger("skatteverket-audit", sink))
  return sink


class TestWriteSkatteverketAudit:
  async def test_the_row_outlasts_the_callers_rollback_and_keeps_the_tenant_metadata(self, world: World, records: list[Any]) -> None:
    company_id, user_id = await world.company("5560000001"), str(world.user.id)
    await write_skatteverket_audit(
      world.session,
      SkvAuditActor(company_id, user_id),
      endpoint="/momsdeklarationer",
      auth_mode="user",
      outcome="ok",
      response_status=200,
      correlation_id="corr-1",
    )
    await world.session.rollback()

    [row] = await world.audit(company_id)
    assert (str(row["company_id"]), str(row["user_id"])) == (company_id, user_id)
    assert (row["endpoint"], row["outcome"], row["response_status"], row["correlation_id"]) == ("/momsdeklarationer", "ok", 200, "corr-1")
    assert records == []

  async def test_a_call_the_system_made_has_no_user(self, world: World) -> None:
    company_id = await world.company("5560000001")
    await write_skatteverket_audit(world.session, SkvAuditActor(company_id, None), endpoint="kvittenser", auth_mode="system", outcome="ok", response_status=200)
    [row] = await world.audit(company_id)
    assert (str(row["company_id"]), row["user_id"], row["endpoint"]) == (company_id, None, "kvittenser")

  async def test_a_failed_insert_keeps_the_flow_alive_and_is_logged_with_its_correlation(self, world: World, records: list[Any]) -> None:
    company_id = await world.company("5560000001")
    await write_skatteverket_audit(
      world.session,
      SkvAuditActor(str(uuid4()), str(world.user.id)),
      endpoint="/momsdeklarationer",
      auth_mode="user",
      outcome="internal_error",
      correlation_id="corr-2",
    )
    [record] = records
    assert (record["level"], record["msg"]) == ("error", "skatteverket_api_audit_log insert failed")
    assert (record["endpoint"], record["outcome"], record["correlationId"]) == ("/momsdeklarationer", "internal_error", "corr-2")
    assert "skatteverket_api_audit_log_company_id_fkey" in record["error"]
    assert await world.audit(company_id) == []  # the session still answers

  async def test_a_connection_that_cannot_be_opened_is_logged_too(self, world: World, records: list[Any], monkeypatch: pytest.MonkeyPatch) -> None:
    async def unreachable(*_: Any) -> None:
      raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(audit, "written", unreachable)
    await write_skatteverket_audit(world.session, SkvAuditActor(str(uuid4()), None), endpoint="x", auth_mode="system", outcome="ok", correlation_id="corr-3")
    [record] = records
    assert (record["msg"], record["correlationId"], record["error"]) == ("skatteverket_api_audit_log insert threw", "corr-3", "connection refused")


class TestAuthMode:
  async def test_records_which_credentials_the_call_ran_on(self, world: World) -> None:
    company_id = await world.company("5560000001")
    actor = SkvAuditActor(company_id, str(world.user.id))
    await write_skatteverket_audit(world.session, actor, endpoint="user", auth_mode="user", outcome="ok", response_status=200)
    await write_skatteverket_audit(world.session, actor, endpoint="system", auth_mode="system", outcome="ok", response_status=200)
    assert {row["endpoint"]: row["auth_mode"] for row in await world.audit(company_id)} == {"user": "user", "system": "system"}

  async def test_a_refused_insert_is_not_retried(self, world: World, records: list[Any]) -> None:
    company_id = await world.company("5560000001")
    async with statements(world.session) as ran:
      await write_skatteverket_audit(
        world.session,
        SkvAuditActor(company_id, None),
        endpoint="x",
        auth_mode="system",
        outcome="unknown",  # type: ignore[arg-type]
      )
    assert len([statement for statement in ran if "INSERT INTO skatteverket_api_audit_log" in statement]) == 1
    assert [record["level"] for record in records] == ["error"]


class TestAuditUserIdFor:
  async def test_names_the_personal_tokens_owner_and_no_one_for_system_credentials(self) -> None:
    assert audit_user_id_for(SkvAuth("user", "owner-1", "company-1")) == "owner-1"
    assert audit_user_id_for(SYSTEM_AUTH) is None
