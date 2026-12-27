"""Which credentials a READ runs on (src/extensions/general/skatteverket/lib/resolve-auth.ts): the skattekonto sync, the
kvittens polling, the inlämnat and beslutat checks.

1. The system credentials, when the mode is 'on', the flow is configured and the company's connection row shows the required
   behörighet as granted. 2. A member's stored token: the caller's own when it exists, else the most recently issued active
one, since the data belongs to the company and not to the person who connected it (#1673). A row serves only while its owner
is still a member, and a refresh writes back to the owner's row.

Write paths (moms utkast and lås, AGI submit) stay on the CALLER's own token: the BankID signing step is personal."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.common.logger import create_logger
from api.skatteverket.api_client import SYSTEM_AUTH, SkvAuth, get_skatteverket_environment
from api.skatteverket.connection_store import SkvBehorighet, SkvEnvironment, get_connection, keep_rows_on_current_org_number
from api.skatteverket.system_auth.config import get_system_auth_mode, is_system_auth_configured

log = create_logger("skatteverket-resolve-auth")


def current_skv_environment() -> SkvEnvironment:
  return "production" if get_skatteverket_environment() == "prod" else "test"


@dataclass(frozen=True, slots=True)
class ReadAuth:
  """`token_user_id`: the token-owning user (who a notification goes to); None in pure system mode."""

  auth: SkvAuth
  source: Literal["system", "user"]
  token_user_id: str | None


@dataclass(frozen=True, slots=True)
class NoReadAuth:
  reason: Literal["no_token", "needs_reconsent"]


async def has_verified_grant(session: AsyncSession, company_id: str, behorighet: SkvBehorighet) -> bool:
  """The connection row has the behörighet granted AND the company still answers for the org number it was verified on."""
  connection = await get_connection(session, company_id, current_skv_environment())
  if connection is None:
    return False
  grant = connection.lasombud_status if behorighet == "lasombud" else connection.moms_ombud_status
  if grant != "granted" or connection.status not in ("verified", "partial"):
    return False
  return len(await keep_rows_on_current_org_number(session, [connection])) == 1


def is_system_read_active() -> bool:
  """System (ombud) reads are switched on and configured in this deployment."""
  return get_system_auth_mode() == "on" and is_system_auth_configured()


async def has_ombud_read_access(session: AsyncSession, company_id: str) -> bool:
  """The company's background reads run on the ombud credentials, so a dead personal BankID session is no reason to ask
  anyone to log in again."""
  return is_system_read_active() and await has_verified_grant(session, company_id, "lasombud")


async def resolve_read_auth(session: AsyncSession, company_id: str, *, requires: SkvBehorighet, user_id: str | None = None) -> ReadAuth | NoReadAuth:
  if is_system_read_active() and await has_verified_grant(session, company_id, requires):
    token = None if user_id else await find_company_token_user(session, company_id)
    return ReadAuth(SYSTEM_AUTH, "system", user_id or (token.user_id if token else None))
  return await resolve_user_read_auth(session, company_id, user_id=user_id)


async def resolve_user_read_auth(session: AsyncSession, company_id: str, *, user_id: str | None = None) -> ReadAuth | NoReadAuth:
  """The user-token half, for reads no ombud role covers. AGI kvittens reads need "Registreringsombud
  arbetsgivardeklaration", which nobody asks companies for: routing them through the läsombud grant would send a
  skattekonto credential to the AGI API, whose 403 would then revoke the skattekonto grant."""
  token = await find_company_token_user(session, company_id, prefer_user_id=user_id)
  if token is None:
    return NoReadAuth("no_token")
  if token.needs_reconsent:
    return NoReadAuth("needs_reconsent")
  return ReadAuth(SkvAuth("user", token.user_id, company_id), "user", token.user_id)


@dataclass(frozen=True, slots=True)
class CompanyTokenUser:
  """`created_at`: when the serving row was issued (the last consent or refresh)."""

  user_id: str
  needs_reconsent: bool
  created_at: datetime


class _OwnedRow(Protocol):
  @property
  def company_id(self) -> str: ...
  @property
  def user_id(self) -> str: ...


async def keep_rows_of_current_members[T: _OwnedRow](session: AsyncSession, rows: Sequence[T]) -> list[T]:
  """The token rows whose owner is a member of the row's company now, in the order given. Removing a member leaves their token
  row in place, so every pick of whose token serves a company goes through here. Raises when the membership could not be
  read: "could not check" is not "nobody"."""
  if not rows:
    return []
  result = await session.execute(
    text("SELECT company_id, user_id FROM company_members WHERE company_id = ANY(CAST(:ids AS uuid[]))"), {"ids": list({row.company_id for row in rows})}
  )
  members = {(str(r.company_id), str(r.user_id)) for r in result}
  return [row for row in rows if (row.company_id, row.user_id) in members]


@dataclass(frozen=True, slots=True)
class _TokenOwner:
  company_id: str
  user_id: str
  status: str
  created_at: datetime


async def find_company_token_user(session: AsyncSession, company_id: str, *, prefer_user_id: str | None = None) -> CompanyTokenUser | None:
  """The token row that should serve a read for this company: a current member's, an active one before one needing a new
  consent, then the preferred user's own, then the most recently issued. None when there is none, or it could not be read."""
  try:
    async with session.begin_nested():
      result = await session.execute(
        text("SELECT user_id, status, created_at FROM skatteverket_tokens WHERE company_id = :c ORDER BY created_at DESC"), {"c": company_id}
      )
      stored = [_TokenOwner(company_id, str(r.user_id), r.status, r.created_at) for r in result]
  except DBAPIError as e:
    log.warn("failed to look up company token rows", {"companyId": company_id, "error": pg_error_message(e)})
    return None
  try:
    async with session.begin_nested():
      rows = await keep_rows_of_current_members(session, stored)
  except DBAPIError as e:
    log.warn("failed to look up the members behind the company token rows", {"companyId": company_id, "error": pg_error_message(e)})
    return None
  if not rows:
    return None
  pool = [row for row in rows if row.status != "needs_reconsent"] or rows
  pick = next((row for row in pool if prefer_user_id and row.user_id == prefer_user_id), pool[0])
  return CompanyTokenUser(pick.user_id, pick.status == "needs_reconsent", pick.created_at)
