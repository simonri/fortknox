"""Port of tests/pg/extension-wrappers.pg.test.ts (migration 20230101000000_extension_function_wrappers).

public.uuid_generate_v4() and public.gen_random_bytes(integer) are kept in SQL (db_objects disposition sql_keep, in
0001_baseline): thin wrappers over the uuid-ossp and pgcrypto functions in the extensions schema, used by column
defaults (cash_accounts.id, invoice_reminders). The baseline writes them without the VOLATILE keyword, which is the
default, so pg_proc still reads 'v'.

The session fixture runs each test in a transaction it rolls back, so the temp table and the CREATE OR REPLACE of the
idempotency case leave nothing behind.
"""

import re

import pytest
from api.tests.fixtures.pg import scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

UUID_V4 = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.IGNORECASE)


async def test_uuid_generate_v4_exists_in_public_and_returns_a_valid_uuid(session: AsyncSession) -> None:
  value = await scalar(session, "SELECT public.uuid_generate_v4()::text")
  assert value
  assert UUID_V4.match(value)


async def test_uuid_generate_v4_returns_distinct_values_across_calls(session: AsyncSession) -> None:
  rows = (await session.execute(text("SELECT public.uuid_generate_v4() AS uuid UNION ALL SELECT public.uuid_generate_v4()"))).scalars().all()
  assert len(rows) == 2
  assert rows[0] != rows[1]


async def test_uuid_generate_v4_can_be_used_as_a_column_default(session: AsyncSession) -> None:
  await session.execute(text("CREATE TEMP TABLE _test_uuid_default (id uuid PRIMARY KEY DEFAULT public.uuid_generate_v4(), label text)"))
  await session.execute(text("INSERT INTO _test_uuid_default (label) VALUES ('test')"))
  value = await scalar(session, "SELECT id::text FROM _test_uuid_default")
  assert UUID_V4.match(value)
  await session.execute(text("DROP TABLE _test_uuid_default"))


async def test_gen_random_bytes_exists_in_public(session: AsyncSession) -> None:
  assert await scalar(session, "SELECT pg_get_functiondef('public.gen_random_bytes(integer)'::regprocedure) IS NOT NULL") is True


async def test_gen_random_bytes_returns_bytea_of_exactly_n_bytes(session: AsyncSession) -> None:
  for n in (1, 16, 32, 64):
    assert await scalar(session, "SELECT octet_length(public.gen_random_bytes(:n))", n=n) == n


async def test_gen_random_bytes_returns_exactly_16_bytes(session: AsyncSession) -> None:
  # OpenSSL-backed pgcrypto rejects size 0 ("Length not in range"), so the contract is asserted on a positive length.
  assert await scalar(session, "SELECT octet_length(public.gen_random_bytes(16))") == 16


async def test_gen_random_bytes_returns_distinct_values_across_calls(session: AsyncSession) -> None:
  a, b = (await session.execute(text("SELECT public.gen_random_bytes(16), public.gen_random_bytes(16)"))).one()
  assert a != b


async def test_uuid_generate_v4_is_volatile_and_parallel_safe(session: AsyncSession) -> None:
  row = (await session.execute(text("SELECT provolatile::text, proparallel::text FROM pg_proc WHERE oid = 'public.uuid_generate_v4()'::regprocedure"))).one()
  assert tuple(row) == ("v", "s")


async def test_gen_random_bytes_is_volatile_and_parallel_safe(session: AsyncSession) -> None:
  row = (
    await session.execute(text("SELECT provolatile::text, proparallel::text FROM pg_proc WHERE oid = 'public.gen_random_bytes(integer)'::regprocedure"))
  ).one()
  assert tuple(row) == ("v", "s")


async def test_both_wrappers_delegate_to_extensions_schema_functions(session: AsyncSession) -> None:
  by_schema = """
    SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = :schema AND p.proname IN ('uuid_generate_v4', 'gen_random_bytes')
  """
  assert len((await session.execute(text(by_schema), {"schema": "extensions"})).all()) == 2
  assert len((await session.execute(text(by_schema), {"schema": "public"})).all()) == 2


async def test_wrappers_are_defined_in_sql(session: AsyncSession) -> None:
  rows = (
    await session.execute(
      text("""
        SELECT p.proname, l.lanname FROM pg_proc p JOIN pg_language l ON l.oid = p.prolang
        WHERE p.proname IN ('uuid_generate_v4', 'gen_random_bytes') AND p.pronamespace = 'public'::regnamespace
      """)
    )
  ).all()
  assert len(rows) == 2
  for _, language in rows:
    assert language == "sql"


async def test_wrappers_are_idempotent_create_or_replace_succeeds_on_rerun(session: AsyncSession) -> None:
  await session.execute(
    text("""
      CREATE OR REPLACE FUNCTION public.uuid_generate_v4()
      RETURNS uuid LANGUAGE sql VOLATILE PARALLEL SAFE SET search_path = ''
      AS $$ SELECT extensions.uuid_generate_v4(); $$
    """)
  )
  await session.execute(
    text("""
      CREATE OR REPLACE FUNCTION public.gen_random_bytes(size integer)
      RETURNS bytea LANGUAGE sql VOLATILE PARALLEL SAFE SET search_path = ''
      AS $$ SELECT extensions.gen_random_bytes(size); $$
    """)
  )
  value, length = (await session.execute(text("SELECT public.uuid_generate_v4(), octet_length(public.gen_random_bytes(32))"))).one()
  assert value
  assert length == 32


# Beyond Accounted's cases: the header promised these properties but no case pinned them.


async def test_wrappers_pin_an_empty_search_path_and_call_the_extensions_function(session: AsyncSession) -> None:
  rows = (
    await session.execute(
      text("""
        SELECT p.proname, p.proconfig, p.prosrc FROM pg_proc p
        WHERE p.proname IN ('uuid_generate_v4', 'gen_random_bytes') AND p.pronamespace = 'public'::regnamespace
        ORDER BY p.proname
      """)
    )
  ).all()
  assert [name for name, _, _ in rows] == ["gen_random_bytes", "uuid_generate_v4"]
  for name, config, source in rows:
    assert config == ['search_path=""']
    assert f"extensions.{name}(" in source
