"""The TIC budget's own database sessions (port of src/lib/tic-budget/service-client.ts).

A reservation and a shared answer stand whatever happens to the caller's transaction: the Lens call is paid for either way."""

from api.common.db.postgres import AsyncSessionMaker
from api.settings import settings

_sessionmaker: AsyncSessionMaker | None = None


def tic_budget_sessions() -> AsyncSessionMaker | None:
  """None under tests, as Accounted's budget had no service-role client there: it then fails open and the shared cache is skipped."""
  global _sessionmaker
  if settings.is_testing():
    return None
  if _sessionmaker is None:
    from api.common.db.postgres import create_async_sessionmaker
    from api.postgres import create_async_engine

    _sessionmaker = create_async_sessionmaker(create_async_engine("app"))
  return _sessionmaker
