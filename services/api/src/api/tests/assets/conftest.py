"""Shared fixtures for the asset register route tests (assets.api.01).

Accounted's route tests ran the real withRouteContext wrapper and mocked requireAuth, getActiveCompanyId,
requireWritePermission, the Supabase client (a queued mock answering the companies read) and the Supabase-bound
asset-service functions. Here requests run through the real routes against the migrated database: the `client`
fixture authenticates as the test user, the active company and its accounting_framework / entity_type are real rows
(where the TS enqueued a companies row), and the write guard is auth's real one. The asset-service functions the TS
mocked are replaced with `replace`; the pure closing rules the TS kept real run as their TS bodies (closing_fakes)
while closing still stubs them.
"""

from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.assets import closing_fakes
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class Calls:
  def __init__(self) -> None:
    self.args: list[tuple[Any, ...]] = []
    self.kwargs: list[dict[str, Any]] = []

  @property
  def called(self) -> bool:
    return bool(self.args)


def replace(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, *, returns: Any = None, raises: BaseException | None = None) -> Calls:
  """vi.fn().mockResolvedValue / mockRejectedValue on an async export, recording each call."""
  calls = Calls()

  async def run(*args: Any, **kwargs: Any) -> Any:
    calls.args.append(args)
    calls.kwargs.append(kwargs)
    if raises is not None:
      raise raises
    return returns

  monkeypatch.setattr(module, name, run)
  return calls


def coded_error(code: str, message: str | None = None) -> Exception:
  """The TS tests' `Object.assign(new Error(message), { code })`."""
  err = Exception(message or code)
  err.code = code  # type: ignore[attr-defined]
  return err


@pytest.fixture(autouse=True)
def _closing_rules(monkeypatch: pytest.MonkeyPatch) -> None:
  closing_fakes.install(monkeypatch)


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  """The test user's active company (an aktiebolag on K2, the column default), which they own."""
  return await make_company(session, user)


async def set_framework(session: AsyncSession, company_id: UUID, framework: str, entity_type: str | None = None) -> None:
  """The companies row the TS enqueued: `{accounting_framework, entity_type}`."""
  await session.execute(text("UPDATE companies SET accounting_framework = :f WHERE id = :id"), {"f": framework, "id": company_id})
  if entity_type is not None:
    await session.execute(text("UPDATE companies SET entity_type = :e WHERE id = :id"), {"e": entity_type, "id": company_id})
