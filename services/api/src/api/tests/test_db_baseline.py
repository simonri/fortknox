"""The database baseline (PLAN.md section 4.1): the app.* session context, sanctioned flags, and the schema itself."""

import re
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.auth.schemas import UserInfo
from api.common.db import DBContext, db_context, sanctioned, set_session_context
from api.common.db.postgres import create_async_engine
from api.models import sql as sql_entities
from api.settings import settings
from api.tests.fixtures.database import get_database_url
from api.users.dependencies import get_current_db_user
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

OWN_FUNCTIONS = """
  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
  WHERE n.nspname IN ('public', 'app') AND p.prokind = 'f'
    AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')
"""
CONTEXT = "SELECT app.current_user_id(), app.current_company_id(), app.actor_type(), app.actor_label()"


async def _context(session: AsyncSession) -> tuple:
  return tuple((await session.execute(text(CONTEXT))).one())


async def _setting(session: AsyncSession, name: str) -> str | None:
  return (await session.execute(text("SELECT current_setting(:n, true)"), {"n": name})).scalar_one()


@pytest_asyncio.fixture
async def engine(worker_id: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(
    dsn=get_database_url(worker_id),
    application_name=f"test_{worker_id}",
    pool_size=1,
    pool_recycle=settings.DATABASE_POOL_RECYCLE_SECONDS,
  )
  yield engine
  await engine.dispose()


async def _company(session: AsyncSession) -> tuple[UUID, UUID]:
  user_id, company_id = uuid4(), uuid4()
  await session.execute(text("INSERT INTO users (id, auth0_sub, email) VALUES (:id, :sub, 'kim@example.se')"), {"id": user_id, "sub": f"auth0|{user_id}"})
  await session.execute(
    text("INSERT INTO companies (id, name, entity_type, created_by) VALUES (:id, 'Acme AB', 'aktiebolag', :u)"), {"id": company_id, "u": user_id}
  )
  return user_id, company_id


@pytest.mark.asyncio
class TestSessionContext:
  async def test_unset_context_reads_as_null(self, session: AsyncSession) -> None:
    assert await _context(session) == (None, None, None, None)

  async def test_a_transaction_begun_in_a_context_carries_it(self, session: AsyncSession) -> None:
    user_id, company_id = uuid4(), uuid4()
    with db_context(DBContext(user_id=user_id, company_id=company_id, actor_type="api_key", actor_label="CI key")):
      assert await _context(session) == (user_id, company_id, "api_key", "CI key")

  async def test_a_context_set_mid_transaction_applies_at_once(self, session: AsyncSession) -> None:
    await session.execute(text("SELECT 1"))
    user_id = uuid4()
    await set_session_context(session, DBContext(user_id=user_id, actor_type="user"))
    assert await _context(session) == (user_id, None, "user", None)

  async def test_the_context_does_not_outlive_its_transaction(self, engine: AsyncEngine) -> None:
    with db_context(DBContext(user_id=uuid4(), actor_type="cron", actor_label="nightly")):
      async with AsyncSession(engine) as s, s.begin():
        assert (await _context(s))[2] == "cron"
    # The pool has one connection, so this is the same one.
    async with AsyncSession(engine) as s, s.begin():
      assert await _context(s) == (None, None, None, None)

  async def test_an_authenticated_request_acts_as_its_user(self, session: AsyncSession) -> None:
    user = await get_current_db_user(UserInfo(sub="auth0|context-test", email="kim@example.se"), session)
    assert await _context(session) == (user.id, None, None, None)

  async def test_audit_rows_record_the_actor(self, session: AsyncSession) -> None:
    user_id, company_id = await _company(session)
    await set_session_context(session, DBContext(user_id=user_id, company_id=company_id, actor_type="mcp_oauth", actor_label="Claude"))
    await session.execute(
      text("INSERT INTO extension_data (user_id, extension_id, key, company_id) VALUES (:u, 'x', 'k', :c)"), {"u": user_id, "c": company_id}
    )
    row = (await session.execute(text("SELECT user_id, action, actor_type, actor_label FROM audit_log WHERE table_name = 'extension_data'"))).one()
    assert tuple(row) == (user_id, "INSERT", "mcp_oauth", "Claude")


@pytest.mark.asyncio
class TestSanctioned:
  async def test_sets_the_flags_for_the_block_only(self, session: AsyncSession) -> None:
    repair = uuid4()
    async with sanctioned(session, "gnubok.allow_delete", "accounted.peppol_projection_update", sie_repair_job=repair):
      assert await _setting(session, "gnubok.allow_delete") == "true"
      assert await _setting(session, "accounted.peppol_projection_update") == "1"
      assert await _setting(session, "app.sie_repair_job") == str(repair)
    assert await _setting(session, "gnubok.allow_delete") == ""
    assert await _setting(session, "app.sie_repair_job") == ""

  async def test_refuses_unknown_flags(self, session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="gnubok.allow_everything"):
      async with sanctioned(session, "gnubok.allow_delete", "gnubok.allow_everything"):
        pass

  async def test_sandbox_teardown_unlocks_a_write_once_log(self, session: AsyncSession) -> None:
    user_id, company_id = await _company(session)
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, entity_type, is_sandbox) VALUES (:c, :u, 'aktiebolag', true)"),
      {"c": company_id, "u": user_id},
    )
    await session.execute(
      text("""
        INSERT INTO dimension_retag_log (company_id, journal_entry_id, line_id, old_dimensions, new_dimensions, reason)
        VALUES (:c, :e, :l, '{}', '{}', 'test')
      """),
      {"c": company_id, "e": uuid4(), "l": uuid4()},
    )
    delete = text("DELETE FROM dimension_retag_log WHERE company_id = :c")
    with pytest.raises(DBAPIError, match="oföränderlig"):
      async with session.begin_nested():
        await session.execute(delete, {"c": company_id})
    async with sanctioned(session, "gnubok.sandbox_cleanup"):
      assert (await session.execute(delete, {"c": company_id})).rowcount == 1

  async def test_a_refused_write_keeps_the_triggers_message(self, session: AsyncSession) -> None:
    _, company_id = await _company(session)
    await session.execute(
      text("""
        INSERT INTO dimension_retag_log (company_id, journal_entry_id, line_id, old_dimensions, new_dimensions, reason)
        VALUES (:c, :e, :l, '{}', '{}', 'test')
      """),
      {"c": company_id, "e": uuid4(), "l": uuid4()},
    )
    with pytest.raises(DBAPIError, match="oföränderlig"):
      async with sanctioned(session, "gnubok.sandbox_cleanup"):
        await session.execute(text("UPDATE dimension_retag_log SET reason = 'changed' WHERE company_id = :c"), {"c": company_id})


@pytest.mark.asyncio
class TestBaselineSchema:
  async def test_no_row_level_security_is_left(self, session: AsyncSession) -> None:
    assert (await session.execute(text("SELECT count(*) FROM pg_policy"))).scalar_one() == 0
    rls = await session.execute(text("SELECT count(*) FROM pg_class WHERE relrowsecurity AND relnamespace = 'public'::regnamespace"))
    assert rls.scalar_one() == 0

  async def test_no_function_reads_supabase_auth(self, session: AsyncSession) -> None:
    rows = await session.execute(text("SELECT p.proname, pg_get_functiondef(p.oid)" + OWN_FUNCTIONS))
    offending = [name for name, body in rows if re.search(r"\bauth\.[a-z_]+|request\.jwt|gnubok\.actor_", body)]
    assert offending == []

  async def test_every_function_body_compiles(self, session: AsyncSession) -> None:
    """The baseline creates functions with check_function_bodies off; the rewritten bodies must still be valid."""
    await session.execute(
      text("""
        DO $$ DECLARE r record; BEGIN
          PERFORM set_config('check_function_bodies', 'on', true);
          FOR r IN SELECT p.oid, l.lanvalidator FROM pg_proc p JOIN pg_language l ON l.oid = p.prolang
                   WHERE p.pronamespace::regnamespace::text IN ('public', 'app') AND l.lanvalidator <> 0
                     AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')
          LOOP EXECUTE format('SELECT %s(%s)', r.lanvalidator::regproc, r.oid); END LOOP;
        END $$
      """)
    )

  async def test_live_entities_match_the_database(self, session: AsyncSession) -> None:
    functions = await session.execute(text("SELECT count(*)" + OWN_FUNCTIONS))
    triggers = await session.execute(text("SELECT count(*) FROM pg_trigger WHERE NOT tgisinternal"))
    assert len(sql_entities.functions()) == functions.scalar_one()
    assert len(sql_entities.triggers()) == triggers.scalar_one()

  @pytest.mark.parametrize(
    ("table", "rows"),
    [
      ("agent_atom_registry", 154),
      ("processing_event_types", 64),
      ("booking_template_library", 26),
      ("skattekonto_rules", 11),
      ("currencies", 8),
      ("collection_sync_state", 1),
      ("ai_model_prices", 3),
      ("salary_payroll_config", 1),
    ],
  )
  async def test_reference_data_is_seeded(self, session: AsyncSession, table: str, rows: int) -> None:
    assert (await session.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one() == rows

  async def test_user_foreign_keys_point_at_users(self, session: AsyncSession) -> None:
    count = await session.execute(text("SELECT count(*) FROM pg_constraint WHERE contype = 'f' AND confrelid = 'public.users'::regclass"))
    assert count.scalar_one() == 266
