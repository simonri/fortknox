"""set_company_data_choice: the port of Accounted's RPC of the same name (migration 20261021170000), against real
Postgres."""

from uuid import UUID

import pytest
from api.companies.data_choices import service_account_actor_is_admin, set_company_data_choice
from api.models.user import User
from api.tests.fixtures.pg import insert_company_member, insert_user
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _config(session: AsyncSession, company_id: UUID, key: str) -> list[dict]:
  rows = await session.execute(text("SELECT * FROM company_capability_config WHERE company_id = :c AND capability_key = :k"), {"c": company_id, "k": key})
  return [dict(row._mapping) for row in rows]


async def _audit(session: AsyncSession, company_id: UUID) -> list[dict]:
  rows = await session.execute(
    text("SELECT * FROM audit_log WHERE company_id = :c AND table_name = 'company_capability_config' ORDER BY action"), {"c": company_id}
  )
  return [dict(row._mapping) for row in rows]


class TestServiceAccountActorIsAdmin:
  async def test_owners_and_admins_of_a_live_company_only(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    admin, member, outsider = await insert_user(session), await insert_user(session), await insert_user(session)
    await insert_company_member(session, company_id, admin, "admin")
    await insert_company_member(session, company_id, member, "member")
    assert await service_account_actor_is_admin(session, company_id, user.id) is True
    assert await service_account_actor_is_admin(session, company_id, admin) is True
    assert await service_account_actor_is_admin(session, company_id, member) is False
    assert await service_account_actor_is_admin(session, company_id, outsider) is False

    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": company_id})
    assert await service_account_actor_is_admin(session, company_id, user.id) is False


class TestSetCompanyDataChoice:
  async def test_refuses_a_key_that_is_no_data_choice(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    for key in (None, "bank", "AI"):
      assert await set_company_data_choice(session, company_id, key, False, user.id) == {"ok": False, "code": "DATA_CHOICE_UNKNOWN"}

  async def test_requires_enabled(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    with pytest.raises(ValueError, match="p_enabled is required"):
      await set_company_data_choice(session, company_id, "ai", None, user.id)

  async def test_refuses_anyone_but_an_owner_or_admin_and_writes_nothing(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    member = await insert_user(session)
    await insert_company_member(session, company_id, member, "member")
    refused = {"ok": False, "code": "DATA_CHOICE_ADMIN_REQUIRED"}
    assert await set_company_data_choice(session, company_id, "ai", False, member) == refused
    assert await set_company_data_choice(session, company_id, "ai", False, None) == refused
    assert await _config(session, company_id, "ai") == []
    assert await _audit(session, company_id) == []

  async def test_a_choice_equal_to_the_default_writes_nothing(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    assert await set_company_data_choice(session, company_id, "ai", True, user.id) == {"ok": True, "unchanged": True, "key": "ai", "enabled": True}
    assert await set_company_data_choice(session, company_id, "data:pooling", True, user.id) == {
      "ok": True,
      "unchanged": True,
      "key": "data:pooling",
      "enabled": True,
    }
    assert await set_company_data_choice(session, company_id, "data:contribution", False, user.id) == {
      "ok": True,
      "unchanged": True,
      "key": "data:contribution",
      "enabled": False,
    }
    assert await _audit(session, company_id) == []

  async def test_switches_a_choice_with_who_decided_and_an_audit_row_and_again_on_the_same_row(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)

    off = await set_company_data_choice(session, company_id, "ai", False, user.id, "mcp_oauth", "Claude")
    assert off["ok"] is True and off["unchanged"] is False and off["enabled"] is False and off["previous_enabled"] is True
    [row] = await _config(session, company_id, "ai")
    assert str(row["id"]) == off["capability_config_id"]
    assert row["enabled"] is False
    assert (row["source"], row["decided_by"], row["decided_actor_type"], row["decided_actor_label"]) == ("company", user.id, "mcp_oauth", "Claude")
    assert row["decided_at"] is not None and row["pending_operation_id"] is None
    [inserted] = await _audit(session, company_id)
    assert (inserted["action"], inserted["record_id"], inserted["user_id"], inserted["actor_id"]) == ("INSERT", row["id"], user.id, user.id)
    assert inserted["old_state"] is None and inserted["new_state"]["enabled"] is False
    assert (inserted["description"], inserted["actor_type"], inserted["actor_label"]) == ("Switched data choice off: ai", "mcp_oauth", "Claude")

    assert (await set_company_data_choice(session, company_id, "ai", False, user.id))["unchanged"] is True

    on = await set_company_data_choice(session, company_id, "ai", True, user.id)
    assert on["unchanged"] is False and on["previous_enabled"] is False and on["capability_config_id"] == off["capability_config_id"]
    [row] = await _config(session, company_id, "ai")
    assert row["enabled"] is True and row["decided_actor_type"] == "user" and row["decided_actor_label"] is None
    inserted, updated = await _audit(session, company_id)
    assert updated["action"] == "UPDATE" and updated["old_state"]["enabled"] is False and updated["new_state"]["enabled"] is True
    assert updated["description"] == "Switched data choice on: ai"

  async def test_contribution_counts_only_when_switched_on(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    result = await set_company_data_choice(session, company_id, "data:contribution", True, user.id)
    assert result["unchanged"] is False and result["previous_enabled"] is False
    assert [row["enabled"] for row in await _config(session, company_id, "data:contribution")] == [True]

  async def test_an_unknown_actor_type_is_a_user_and_the_label_is_cut_at_200_or_dropped_when_empty(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    await set_company_data_choice(session, company_id, "data:pooling", False, user.id, "robot", "x" * 250)
    [row] = await _config(session, company_id, "data:pooling")
    assert row["decided_actor_type"] == "user" and row["decided_actor_label"] == "x" * 200
    await set_company_data_choice(session, company_id, "data:pooling", True, user.id, "cron", "")
    [row] = await _config(session, company_id, "data:pooling")
    assert row["decided_actor_type"] == "cron" and row["decided_actor_label"] is None
    assert [a["actor_label"] for a in await _audit(session, company_id)] == ["x" * 200, None]
