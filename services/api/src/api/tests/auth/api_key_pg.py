"""Shared helpers of the api_keys pg ports (tests/pg/api-key*.pg.test.ts): rows inserted straight into api_keys and
api_key_companies, as the TS did through the superuser pool, and the allowlist RPCs called through their Python
ports in api.api_keys.service."""

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from api.api_keys.service import create_api_key_with_allowlist, replace_api_key_allowlist, validate_and_increment_api_key
from api.tests.fixtures.pg import Seeded, insert_company, insert_company_member, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_UNSET: Any = object()


def fresh_hash() -> str:
  """key_hash is unique: a fresh random hash per key keeps the cases independent."""
  return uuid4().hex.ljust(64, "0")


async def insert_api_key(
  session: AsyncSession, user_id: UUID, company_id: UUID | None, *, name: str = "pg-real key", scopes: list[str] | None = _UNSET, revoked: bool = False
) -> tuple[UUID, str]:
  key_id, key_hash = uuid4(), fresh_hash()
  await session.execute(
    text("""
      INSERT INTO api_keys (id, user_id, company_id, key_hash, key_prefix, name, scopes, revoked_at)
      VALUES (:id, :u, :c, :h, 'gnubok_sk_test', :n, :s, CASE WHEN :revoked THEN now() END)
    """),
    {"id": key_id, "u": user_id, "c": company_id, "h": key_hash, "n": name, "s": ["companies:read"] if scopes is _UNSET else scopes, "revoked": revoked},
  )
  return key_id, key_hash


async def allow(session: AsyncSession, api_key_id: UUID, company_id: UUID, created_at: datetime | None = None) -> None:
  await session.execute(
    text("INSERT INTO api_key_companies (api_key_id, company_id, created_at) VALUES (:k, :c, COALESCE(CAST(:at AS timestamptz), now()))"),
    {"k": api_key_id, "c": company_id, "at": created_at},
  )


async def create_key(
  session: AsyncSession,
  user_id: UUID,
  company_id: UUID | None,
  company_ids: list[UUID] | None,
  *,
  key_hash: str | None = None,
  name: str | None = "pg-real atomic key",
  scopes: list[str] | None = None,
  mode: str | None = "live",
  client: str | None = None,
  refresh_token_hash: str | None = None,
  sod_acknowledged_at: datetime | None = None,
  sod_acknowledged_by: UUID | None = None,
  unattended_commit_limit: Decimal | None = None,
  read_only_company_ids: Any = _UNSET,
) -> UUID:
  """The create_api_key_with_allowlist call; leaving read_only_company_ids out is the thirteen-parameter call."""
  extra = {} if read_only_company_ids is _UNSET else {"read_only_company_ids": read_only_company_ids}
  return await create_api_key_with_allowlist(
    session,
    user_id=user_id,
    company_id=company_id,
    key_hash=key_hash or fresh_hash(),
    key_prefix="gnubok_sk_test",
    name=name,
    scopes=scopes if scopes is not None else ["companies:read"],
    mode=mode,
    client=client,
    refresh_token_hash=refresh_token_hash,
    sod_acknowledged_at=sod_acknowledged_at,
    sod_acknowledged_by=sod_acknowledged_by,
    unattended_commit_limit=unattended_commit_limit,
    company_ids=company_ids,
    **extra,
  )


async def replace(session: AsyncSession, api_key_id: UUID, company_ids: list[UUID] | None, read_only_company_ids: Any = _UNSET) -> int:
  extra = {} if read_only_company_ids is _UNSET else {"read_only_company_ids": read_only_company_ids}
  return await replace_api_key_allowlist(session, api_key_id=api_key_id, company_ids=company_ids, **extra)


async def allowlist_of(session: AsyncSession, api_key_id: UUID) -> list[UUID]:
  rows = await session.execute(text("SELECT company_id FROM api_key_companies WHERE api_key_id = :k ORDER BY created_at, company_id"), {"k": api_key_id})
  return list(rows.scalars())


async def levels_of(session: AsyncSession, api_key_id: UUID) -> dict[UUID, str]:
  rows = await session.execute(text("SELECT company_id, access FROM api_key_companies WHERE api_key_id = :k"), {"k": api_key_id})
  return {row.company_id: row.access for row in rows}


async def keys_with_hash(session: AsyncSession, key_hash: str) -> int:
  return await scalar(session, "SELECT count(*)::int FROM api_keys WHERE key_hash = :h", h=key_hash)


async def validate(session: AsyncSession, key_hash: str) -> list[dict[str, Any]]:
  """The RPC's rows: none, or the one row it returned."""
  row = await validate_and_increment_api_key(session, key_hash)
  return [] if row is None else [row]


async def second_company(session: AsyncSession, user_id: UUID, name: str, role: str) -> UUID:
  company_id = await insert_company(session, user_id, name=name)
  await insert_company_member(session, company_id, user_id, role)
  return company_id


async def seed_three_companies(session: AsyncSession) -> tuple[Seeded, UUID, UUID]:
  seeded = await seed_company(session)
  return seeded, await second_company(session, seeded.user_id, "Beta AB", "admin"), await second_company(session, seeded.user_id, "Gamma AB", "member")
