"""The SQL helpers revision 0006_platform_schema_01 creates for its tables' defaults and CHECKs, and the part of
erase_user_personal_data it restates.

stockholm_today, request_trace_id, attest_project_attesters_valid, ink3_account_treatments_valid and
ink3_field_overrides_valid stay in SQL (db_objects disposition sql_keep) because a column default or CHECK calls
them. Their own Accounted pg tests (tests/pg/stockholm-today.pg.test.ts, audit-trace-and-rule-versions.pg.test.ts)
are ported by platform.tests.12 and platform.tests.04; these cases pin the definitions the chunk shipped.
"""

import json
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from api.tests.fixtures.pg import insert_company, insert_user, refused, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"


async def _valid(session: AsyncSession, function: str, value: object) -> bool:
  return await scalar(session, f"SELECT public.{function}(CAST(:v AS jsonb))", v=json.dumps(value))


class TestStockholmToday:
  @pytest.mark.parametrize("zone", ["UTC", "Pacific/Kiritimati", "Etc/GMT+12"])
  async def test_is_the_swedish_day_in_any_session_zone(self, session: AsyncSession, zone: str) -> None:
    await session.execute(text(f"SET LOCAL TIME ZONE '{zone}'"))
    today = await scalar(session, "SELECT public.stockholm_today()")
    now = await scalar(session, "SELECT now()")
    assert today == now.astimezone(ZoneInfo("Europe/Stockholm")).date()

  async def test_is_the_default_of_byra_task_rules_starts_on(self, session: AsyncSession) -> None:
    default = await scalar(
      session,
      "SELECT pg_get_expr(d.adbin, d.adrelid) FROM pg_attrdef d JOIN pg_attribute a ON a.attrelid = d.adrelid AND a.attnum = d.adnum "
      + "WHERE d.adrelid = 'public.byra_task_rules'::regclass AND a.attname = 'starts_on'",
    )
    assert default == "stockholm_today()"


class TestRequestTraceId:
  async def _trace(self, session: AsyncSession, headers: str | None) -> str | None:
    if headers is not None:
      await session.execute(text("SELECT set_config('request.headers', :h, true)"), {"h": headers})
    return await scalar(session, "SELECT public.request_trace_id()")

  async def test_reads_the_trace_header(self, session: AsyncSession) -> None:
    assert await self._trace(session, json.dumps({"x-accounted-trace": TRACE, "user-agent": "supabase-js-node"})) == TRACE

  async def test_is_null_without_the_header(self, session: AsyncSession) -> None:
    assert await self._trace(session, None) is None
    assert await self._trace(session, json.dumps({"user-agent": "supabase-js-node"})) is None
    assert await self._trace(session, "") is None

  async def test_takes_only_32_lowercase_hex(self, session: AsyncSession) -> None:
    assert await self._trace(session, json.dumps({"x-accounted-trace": TRACE.upper()})) is None
    assert await self._trace(session, json.dumps({"x-accounted-trace": TRACE[1:]})) is None
    assert await self._trace(session, json.dumps({"x-accounted-trace": TRACE + "0"})) is None

  async def test_is_the_default_of_audit_log_trace_id(self, session: AsyncSession) -> None:
    await session.execute(text("SELECT set_config('request.headers', :h, true)"), {"h": json.dumps({"x-accounted-trace": TRACE})})
    trace = await scalar(session, "INSERT INTO audit_log (action, table_name) VALUES ('SECURITY_EVENT', 'pg_trace_test') RETURNING trace_id")
    assert trace == TRACE


class TestAttestProjectAttestersValid:
  async def test_accepts_projects_mapped_to_user_ids(self, session: AsyncSession) -> None:
    assert await _valid(session, "attest_project_attesters_valid", {"P1": [str(uuid4())], "Bygg": [str(uuid4()), str(uuid4())]})
    assert await _valid(session, "attest_project_attesters_valid", {})

  @pytest.mark.parametrize(
    "value",
    [
      [],
      {"P1": []},
      {"P1": "not-a-list"},
      {"P1": [1]},
      {"P1": ["not-a-uuid"]},
      {"P1": [str(uuid4()).upper()]},
      {" P1": [str(uuid4())]},
      {"P{1}": [str(uuid4())]},
      {"": [str(uuid4())]},
      {"x" * 41: [str(uuid4())]},
      {"P1": [str(uuid4()) for _ in range(51)]},
    ],
  )
  async def test_refuses_anything_else(self, session: AsyncSession, value: object) -> None:
    assert not await _valid(session, "attest_project_attesters_valid", value)


class TestInk3AccountTreatmentsValid:
  async def test_accepts_result_accounts_with_a_treatment(self, session: AsyncSession) -> None:
    assert await _valid(session, "ink3_account_treatments_valid", {"3010": "exempt", "5010": "taxable", "8999": "shared"})

  @pytest.mark.parametrize("value", [[], {"2010": "exempt"}, {"9010": "exempt"}, {"301": "exempt"}, {"3010": "other"}, {"3010": 1}])
  async def test_refuses_anything_else(self, session: AsyncSession, value: object) -> None:
    assert not await _valid(session, "ink3_account_treatments_valid", value)


class TestInk3FieldOverridesValid:
  async def test_accepts_whole_numbers_booleans_and_short_strings(self, session: AsyncSession) -> None:
    assert await _valid(session, "ink3_field_overrides_valid", {"1234": 5, "1235": True, "1236": "x", "1237": -999999999999})

  @pytest.mark.parametrize("value", [[], {"12345": 1}, {"123a": 1}, {"1234": 1.5}, {"1234": 1000000000000}, {"1234": ""}, {"1234": "x" * 37}, {"1234": None}])
  async def test_refuses_anything_else(self, session: AsyncSession, value: object) -> None:
    assert not await _valid(session, "ink3_field_overrides_valid", value)

  async def test_is_a_check_on_ink3_underlag_inputs(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    async with refused(session, "ink3_underlag_inputs_field_overrides_check"):
      await session.execute(
        text(
          "INSERT INTO ink3_underlag_inputs (company_id, fiscal_period_id, field_overrides, updated_by) "
          + "VALUES (:c, gen_random_uuid(), '{\"1234\": 1.5}'::jsonb, :u)"
        ),
        {"c": company_id, "u": user_id},
      )


class TestErasureReachesThisChunksTables:
  async def test_deletes_the_users_formation_drafts_and_bank_psu_ids(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    other_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    for u in (user_id, other_id):
      await session.execute(text("INSERT INTO company_formations (user_id, answers) VALUES (:u, '{\"name\": \"Ny AB\"}')"), {"u": u})
    connection_id = await scalar(
      session,
      "INSERT INTO bank_connections (user_id, company_id, provider, status) VALUES (:u, :c, 'seb-se', 'active') RETURNING id",
      u=user_id,
      c=company_id,
    )
    await session.execute(
      text("INSERT INTO bank_connection_psus (connection_id, company_id, psu_id_enc, source) VALUES (:b, :c, 'enc', 'typed')"),
      {"b": connection_id, "c": company_id},
    )

    await session.execute(text("SELECT erase_user_personal_data(:u)"), {"u": user_id})

    assert await scalar(session, "SELECT count(*) FROM company_formations WHERE user_id = :u", u=user_id) == 0
    assert await scalar(session, "SELECT count(*) FROM company_formations WHERE user_id = :u", u=other_id) == 1
    assert await scalar(session, "SELECT count(*) FROM bank_connection_psus WHERE connection_id = :b", b=connection_id) == 0

  async def test_no_longer_names_the_dropped_extension_toggles(self, session: AsyncSession) -> None:
    definition = await scalar(session, "SELECT pg_get_functiondef('public.erase_user_personal_data(uuid)'::regprocedure)")
    assert "extension_toggles" not in definition
    assert await scalar(session, "SELECT to_regclass('public.extension_toggles')") is None
