"""Shared fixtures for the workspace tests: the `client` fixture's user in a company of their own."""

from typing import Any

import httpx
import pytest_asyncio
from api.common.route_context import request_user
from api.models.user import User
from api.tests.fixtures.pg import Seeded, insert_company, insert_company_member, insert_fiscal_period, set_active_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest_asyncio.fixture
async def tenant(session: AsyncSession, user: User) -> Seeded:
  """The `client` fixture's user, owner of their active company, with an open 2026 fiscal period."""
  company_id = await insert_company(session, user.id)
  await insert_company_member(session, company_id, user.id, "owner")
  await set_active_company(session, user.id, company_id)
  return Seeded(user.id, company_id, await insert_fiscal_period(session, user.id, company_id))


async def set_role(session: AsyncSession, tenant: Seeded, role: str) -> None:
  await session.execute(
    text("UPDATE company_members SET role = :r WHERE company_id = :c AND user_id = :u"), {"r": role, "c": tenant.company_id, "u": tenant.user_id}
  )


async def settings_row(session: AsyncSession, tenant: Seeded, **values: Any) -> None:
  """The company's settings row with these values."""
  columns = ", ".join(values)
  params = ", ".join(f":{k}" for k in values)
  sets = ", ".join(f"{k} = EXCLUDED.{k}" for k in values)
  await session.execute(
    text(f"INSERT INTO company_settings (company_id, user_id, {columns}) VALUES (:c, :u, {params}) ON CONFLICT (company_id) DO UPDATE SET {sets}"),
    {"c": tenant.company_id, "u": tenant.user_id, **values},
  )


async def anonymous(app: FastAPI, url: str) -> httpx.Response:
  """A GET without a signed-in user."""
  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
      return await anon.get(url)
  finally:
    app.dependency_overrides[request_user] = override
