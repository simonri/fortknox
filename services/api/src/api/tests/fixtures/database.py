import hashlib
import os
from collections.abc import AsyncIterator, Callable, Coroutine
from pathlib import Path

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from api.common.db.postgres import create_async_engine
from api.models.base import Model
from api.settings import settings
from pydantic_core import Url
from pytest_mock import MockerFixture
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy_utils import create_database, drop_database


def _database_name(worker_id: str) -> str:
  # Slot 0 keeps the plain names; see the slots in services/api/conftest.py.
  slot = int(os.environ.get("FORTKNOX_TEST_SLOT", "0"))
  return f"{settings.POSTGRES_DB}_{worker_id}" if slot == 0 else f"{settings.POSTGRES_DB}_s{slot}_{worker_id}"


def _url(database: str, driver: str) -> str:
  return str(
    Url.build(
      scheme=f"postgresql+{driver}",
      username=settings.POSTGRES_USER,
      password=settings.POSTGRES_PASSWORD,
      host=settings.POSTGRES_HOST,
      port=settings.POSTGRES_PORT,
      path=database,
    )
  )


def get_database_url(worker_id: str, driver: str = "asyncpg") -> str:
  return _url(_database_name(worker_id), driver)


MIGRATIONS = Path(__file__).resolve().parents[4] / "migrations"
TEMPLATE_PREFIX = f"{settings.POSTGRES_DB}_tpl_"


def _migrations_digest() -> str:
  digest = hashlib.sha256()
  for path in sorted(p for p in MIGRATIONS.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
    digest.update(path.relative_to(MIGRATIONS).as_posix().encode())
    digest.update(path.read_bytes())
  return digest.hexdigest()[:16]


def _upgrade_to_head(connection: Connection) -> None:
  # No ini file: env.py would hand the test run's logging to alembic.ini's config.
  config = Config()
  config.set_main_option("script_location", str(MIGRATIONS))
  config.attributes["connection"] = connection
  command.upgrade(config, "head")


async def _build_template(admin: Connection, name: str) -> None:
  """Built under a name of its own and renamed when complete: a run killed halfway must not leave an unmigrated
  database that every later run copies as the template."""
  building = f"{name}_building"
  admin.execute(text(f'DROP DATABASE IF EXISTS "{building}"'))
  create_database(_url(building, "psycopg2"))
  engine = create_async_engine(
    dsn=_url(building, "asyncpg"), application_name="test_template", pool_size=1, pool_recycle=settings.DATABASE_POOL_RECYCLE_SECONDS
  )
  try:
    async with engine.begin() as conn:
      await conn.run_sync(_upgrade_to_head)
  except BaseException:
    await engine.dispose()
    drop_database(_url(building, "psycopg2"))
    raise
  await engine.dispose()
  admin.execute(text(f'ALTER DATABASE "{building}" RENAME TO "{name}"'))


async def _create_from_template(database: str) -> None:
  """Alembic owns the schema (PLAN 4.1 step 7), so each worker's database is a copy of one migrated to head.

  The migrated template is built once per migrations digest and shared by every worker and run: migrating
  the baseline in parallel would run out of lock table, and copying is much faster than migrating."""
  template = TEMPLATE_PREFIX + _migrations_digest()
  admin = create_engine(_url("postgres", "psycopg2"), isolation_level="AUTOCOMMIT")
  try:
    with admin.connect() as conn:
      conn.execute(text("SELECT pg_advisory_lock(hashtext(:k))"), {"k": TEMPLATE_PREFIX})
      try:
        exists = conn.execute(text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": template}).first()
        if not exists:
          await _build_template(conn, template)
          stale = conn.execute(
            text("SELECT datname FROM pg_database WHERE datname LIKE :p AND datname <> :n"),
            {"p": TEMPLATE_PREFIX + "%", "n": template},
          ).scalars()
          for name in stale:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        conn.execute(text(f'DROP DATABASE IF EXISTS "{database}"'))
        conn.execute(text(f'CREATE DATABASE "{database}" TEMPLATE "{template}"'))
      finally:
        conn.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": TEMPLATE_PREFIX})
  finally:
    admin.dispose()


@pytest_asyncio.fixture(scope="session", loop_scope="session", autouse=True)
async def initialize_test_database(worker_id: str) -> AsyncIterator[None]:
  await _create_from_template(_database_name(worker_id))

  yield

  drop_database(get_database_url(worker_id, "psycopg2"))


@pytest_asyncio.fixture
async def session(worker_id: str, mocker: MockerFixture) -> AsyncIterator[AsyncSession]:
  engine = create_async_engine(
    dsn=get_database_url(worker_id),
    application_name=f"test_{worker_id}",
    pool_size=settings.DATABASE_POOL_SIZE,
    pool_recycle=settings.DATABASE_POOL_RECYCLE_SECONDS,
  )
  connection = await engine.connect()
  transaction = await connection.begin()

  session = AsyncSession(bind=connection, expire_on_commit=False)

  yield session

  await transaction.rollback()
  await connection.close()
  await engine.dispose()


SaveFixture = Callable[[Model], Coroutine[None, None, None]]


def save_fixture_factory(session: AsyncSession) -> SaveFixture:
  async def _save_fixture(model: Model) -> None:
    session.add(model)
    await session.flush()

  return _save_fixture


@pytest.fixture
def save_fixture(session: AsyncSession) -> SaveFixture:
  return save_fixture_factory(session)
