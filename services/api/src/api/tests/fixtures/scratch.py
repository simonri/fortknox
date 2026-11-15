"""A database of a test module's own, for the few pg cases that need transactions that really commit (the `session`
fixture rolls everything back in one outer transaction, where now() never moves and nothing runs concurrently).

Copied from the migrated template like the workers' databases, and dropped when the module is done, so committed rows
never reach the worker's database. tests/integrity/test_pg_cash_history_observers.py does the same inline.
"""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, text

from api.tests.fixtures.database import _create_from_template, _url, get_database_url


@contextmanager
def scratch_database(worker_id: str, suffix: str) -> Iterator[str]:
  """Yield the SQLAlchemy asyncpg URL of a fresh copy of the migrated template named after the worker and `suffix`."""
  name = get_database_url(worker_id).rsplit("/", 1)[1] + "_" + suffix
  asyncio.run(_create_from_template(name))
  try:
    yield _url(name, "asyncpg")
  finally:
    admin = create_engine(_url("postgres", "psycopg2"), isolation_level="AUTOCOMMIT")
    try:
      with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    finally:
      admin.dispose()


def asyncpg_dsn(url: str) -> str:
  """The plain postgresql:// DSN asyncpg.connect takes for a SQLAlchemy asyncpg URL."""
  return url.replace("postgresql+asyncpg://", "postgresql://")
