"""Shared fixtures for the reconciliation tests.

Accounted's tests drove the reconciliation code over queued Supabase doubles; here rows go into the migrated database
through the test's session (rolled back after the test), and the documents bucket is a local one under tmp_path.
"""

from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from api.bookkeeping import documents_bucket as bucket_module
from api.bookkeeping.documents_bucket import LocalDocumentsBucket
from api.common.file_storage import LocalFileStorage
from api.common.route_context import request_user
from api.models.user import User
from api.tests.fixtures.pg import Seeded, insert_company, insert_company_member, insert_fiscal_period, set_active_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> LocalDocumentsBucket:
  """The documents bucket, on local storage under tmp_path."""
  local = LocalDocumentsBucket(LocalFileStorage(tmp_path))
  monkeypatch.setattr(bucket_module, "documents_bucket", lambda: local)
  return local


@pytest_asyncio.fixture
async def tenant(session: AsyncSession, user: User) -> Seeded:
  """The `client` fixture's user, owner of their active company, with an open 2026 fiscal period."""
  company_id = await insert_company(session, user.id, name="Exempelbolaget AB")
  await insert_company_member(session, company_id, user.id, "owner")
  await set_active_company(session, user.id, company_id)
  return Seeded(user.id, company_id, await insert_fiscal_period(session, user.id, company_id))


async def make_viewer(session: AsyncSession, tenant: Seeded) -> None:
  await session.execute(
    text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c AND user_id = :u"), {"c": tenant.company_id, "u": tenant.user_id}
  )


async def anonymous(app: FastAPI, method: str, url: str, **kwargs: Any) -> httpx.Response:
  """The request without a signed-in user (requireAuth's 401)."""
  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
      return await anon.request(method, url, **kwargs)
  finally:
    app.dependency_overrides[request_user] = override


class Recorder:
  """A vi.fn(): records each call's arguments and answers with `result` (or raises it when it is an exception)."""

  def __init__(self, result: Any = None) -> None:
    self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    self.result = result

  async def __call__(self, *args: Any, **kwargs: Any) -> Any:
    self.calls.append((args, kwargs))
    if isinstance(self.result, BaseException):
      raise self.result
    return self.result
