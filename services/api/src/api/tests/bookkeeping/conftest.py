"""Shared fixtures for the bookkeeping route tests.

Accounted's route tests mocked requireAuth, getActiveCompanyId, requireWritePermission and the Supabase client (or
the service behind the route). Here requests run through the real routes against the migrated database: the `client`
fixture authenticates as the test user, the active company is resolved for real from the rows a test inserts, and
the write guard is auth's real one (a viewer is refused). Where a TS test mocked a service, the Python test replaces
the same service function with monkeypatch.

Owner stubs the routes call on their failure paths are faked only while they still raise PortStub
(`fake_while_stubbed`), so the cases run the real ports once the owners land.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.agent import service as operations
from api.common.errors import error_response, error_response_from_code
from api.common.js_error import UNDEFINED
from api.common.route_context import request_user
from api.models.user import User
from api.tests.bookkeeping.invoice_fakes import Captured, make_captured
from api.tests.fixtures.pg import insert_company, insert_user
from api.tests.tenancy.conftest import fake_while_stubbed, make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def session_failure_response(outcome: Any, log: Any, request_id: str) -> Any:
  """src/lib/operations/session.ts sessionFailureResponse, line for line (agent owns it)."""
  if outcome.error is not None:
    return error_response(outcome.error, log, request_id=request_id)
  return error_response_from_code(
    outcome.code,
    log,
    request_id=request_id,
    details=outcome.details if outcome.details is not None else UNDEFINED,
    message_sv=outcome.message_sv or None,
  )


@pytest.fixture(autouse=True)
def _session_door(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_while_stubbed(monkeypatch, operations, "session_failure_response", session_failure_response, None, None, "")


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  """The test user's active company (an aktiebolag), which they own."""
  return await make_company(session, user)


@pytest_asyncio.fixture
async def viewer_company(session: AsyncSession, user: User) -> UUID:
  """An active company in which the test user may only read."""
  return await make_company(session, user, role="viewer")


async def insert_period(
  session: AsyncSession,
  company_id: UUID,
  user_id: UUID,
  start: str,
  end: str,
  *,
  name: str | None = None,
  is_closed: bool = False,
  locked: bool = False,
  closed_externally: bool = False,
  closing_entry_id: UUID | None = None,
  previous_period_id: UUID | None = None,
) -> UUID:
  period_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO fiscal_periods (id, user_id, company_id, name, period_start, period_end, is_closed, closed_at, locked_at,
                                  closed_externally, previous_period_id)
      VALUES (:id, :u, :c, :n, :s, :e, :closed, CASE WHEN :closed THEN now() END, CASE WHEN :locked THEN now() END, :ext, :prev)
    """),
    {
      "id": period_id,
      "u": user_id,
      "c": company_id,
      "n": name or f"FY {start[:4]}",
      "s": date.fromisoformat(start),
      "e": date.fromisoformat(end),
      "closed": is_closed,
      "locked": locked or is_closed,
      "ext": closed_externally,
      "prev": previous_period_id,
    },
  )
  return period_id


@pytest_asyncio.fixture
async def other_company_period(session: AsyncSession, company: UUID) -> UUID:
  """The 2025 of a company the test user is not a member of."""
  owner = await insert_user(session)
  return await insert_period(session, await insert_company(session, owner), owner, "2025-01-01", "2025-12-31", name="2025")


async def period_row(session: AsyncSession, period_id: UUID | str) -> Any:
  return (await session.execute(text("SELECT * FROM fiscal_periods WHERE id = CAST(:id AS uuid)"), {"id": str(period_id)})).mappings().one()


async def refuse_writes(session: AsyncSession, table: str, *, column: str | None = None) -> None:
  """From here on in the test's transaction, an insert into `table` (or an update of `column`, or of any column) is
  refused with 42501, as the TS mocks answered a refused write: a fault injected without naming the code that writes."""
  name = f"refuse_{uuid4().hex}"
  await session.execute(
    text(f"CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'refused' USING ERRCODE = '42501'; END $$")
  )
  of = f" OF {column}" if column else ""
  await session.execute(text(f"CREATE TRIGGER {name} BEFORE INSERT OR UPDATE{of} ON {table} FOR EACH ROW EXECUTE FUNCTION {name}()"))


async def anonymous(app: FastAPI, method: str, url: str, **kwargs: Any) -> httpx.Response:
  """A request without a signed-in user (requireAuth's 401)."""
  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
      return await anon.request(method, url, **kwargs)
  finally:
    app.dependency_overrides[request_user] = override


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> Captured:
  """bookkeeping.api.06's invoice-entry tests: the engine's find_fiscal_period / create_journal_entry replaced as the TS
  mocked findFiscalPeriod / createJournalEntry, the inputs recorded."""
  return make_captured(monkeypatch)


def answers(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, *results: Any) -> list[tuple[Any, ...]]:
  """vi.mocked(fn): `module.name` replaced by one that returns (or raises, for an exception) the results in turn, the
  last one from then on. The recorded calls are the positional arguments after the session, keyword ones as a last
  dict."""
  calls: list[tuple[Any, ...]] = []

  async def fake(*args: Any, **kwargs: Any) -> Any:
    calls.append((*args[1:], kwargs) if kwargs else args[1:])
    result = results[min(len(calls), len(results)) - 1] if results else None
    if isinstance(result, BaseException):
      raise result
    return result

  monkeypatch.setattr(module, name, fake)
  return calls


def error_code(res: httpx.Response) -> str:
  return str(res.json()["error"]["code"])
