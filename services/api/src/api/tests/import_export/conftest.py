"""Shared fixtures for the import route tests: requests run through the real routes against the migrated database, as the
owner of `company` (tests/parties/conftest.py's pattern)."""

from datetime import date
from typing import Any
from uuid import UUID

import pytest_asyncio
from api.models.user import User
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  """The test user's active company, which they own."""
  return await make_company(session, user)


async def insert_import(session: AsyncSession, company_id: UUID, user_id: UUID, **values: Any) -> UUID:
  """A bank_file_imports row."""
  row: dict[str, Any] = {
    "company_id": company_id,
    "user_id": user_id,
    "filename": "kontoutdrag-2026.csv",
    "file_hash": "a" * 64,
    "file_format": "swedbank",
    "transaction_count": 212,
    "status": "completed",
    **values,
  }
  columns = list(row)
  return (
    await session.execute(text(f"INSERT INTO bank_file_imports ({', '.join(columns)}) VALUES ({', '.join(':' + c for c in columns)}) RETURNING id"), row)
  ).scalar_one()


async def insert_transaction(session: AsyncSession, company_id: UUID, user_id: UUID, **values: Any) -> UUID:
  """A transactions row, -250 SEK to ICA Maxi Solna on 2024-06-15 unless told otherwise."""
  row: dict[str, Any] = {
    "company_id": company_id,
    "user_id": user_id,
    "date": date(2024, 6, 15),
    "description": "ICA Maxi Solna",
    "amount": -250,
    "currency": "SEK",
    "category": "uncategorized",
    **values,
  }
  columns = list(row)
  return (
    await session.execute(text(f"INSERT INTO transactions ({', '.join(columns)}) VALUES ({', '.join(':' + c for c in columns)}) RETURNING id"), row)
  ).scalar_one()
