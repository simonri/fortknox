"""Rows the agent tests insert and read."""

import json
from typing import Any
from uuid import uuid4

from api.reconciliation import db
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def insert_row(session: AsyncSession, table: str, **values: Any) -> str:
  """One row; a dict, or a list of them, is stored as jsonb. Returns its id."""
  values.setdefault("id", uuid4())
  jsonb = {k for k, v in values.items() if isinstance(v, dict) or (isinstance(v, list) and v and isinstance(v[0], dict))}
  slots = ", ".join(f"CAST(:{k} AS jsonb)" if k in jsonb else f":{k}" for k in values)
  row = await db.one(
    session, f"INSERT INTO {table} ({', '.join(values)}) VALUES ({slots}) RETURNING id", {k: json.dumps(v) if k in jsonb else v for k, v in values.items()}
  )
  assert row is not None
  return row["id"]


async def pending_operation(session: AsyncSession, tenant: Seeded, conversation_id: str | None, **values: Any) -> str:
  metadata = {"agent_metadata": {"conversation_id": conversation_id}} if conversation_id else {}
  return await insert_row(
    session,
    "pending_operations",
    **{
      "company_id": tenant.company_id,
      "user_id": tenant.user_id,
      "operation_type": "categorize_transaction",
      "title": "Kategorisera: Exempel AB",
      "risk_level": "low",
      "params": {},
      "preview_data": {},
      "actor_type": "agent_chat",
      **metadata,
      **values,
    },
  )


async def scalars(session: AsyncSession, sql: str, **params: Any) -> list[Any]:
  return list((await session.execute(text(sql), params)).scalars())
