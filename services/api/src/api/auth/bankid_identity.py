"""GET /auth/bankid-identity: the signed-in user's own linked BankID identity, as the settings BankID row shows it.

Accounted's BankIdSettings read it with the browser Supabase client under the `auth.uid() = user_id` select policy
(`.from('bankid_identities').select('given_name, surname, linked_at').eq('user_id', user.id).maybeSingle()`).
Fortknox has no browser database client, so this route is that read: the same three columns of the caller's own row,
`{ data: null }` without one. The personnummer columns never leave the server.
"""

from typing import Any
from uuid import UUID

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.auth_route_helpers import auth_ok
from api.auth.require_auth import OptionalUserInfo, require_auth
from api.models.auth import BankidIdentity
from api.postgres import DBSession

router = APIRouter(tags=["auth"])


async def own_bankid_identity(session: AsyncSession, user_id: UUID) -> dict[str, Any] | None:
  row = (
    await session.execute(
      select(BankidIdentity.given_name, BankidIdentity.surname, BankidIdentity.linked_at).where(BankidIdentity.user_id == user_id)
    )
  ).one_or_none()
  if row is None:
    return None
  return {"given_name": row.given_name, "surname": row.surname, "linked_at": row.linked_at.isoformat()}


@router.get("/auth/bankid-identity", summary="The signed-in user's linked BankID identity")
async def get_own_bankid_identity(session: DBSession, info: OptionalUserInfo) -> JSONResponse:
  auth = await require_auth(session, info)
  if auth.error is not None:
    return auth.error
  assert auth.user is not None
  return auth_ok(await own_bankid_identity(session, auth.user.id))
