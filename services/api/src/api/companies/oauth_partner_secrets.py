"""Whether an OAuth request authenticates as its grant's client (Accounted migration 20261127153716): the SQL functions
oauth_client_has_secret and oauth_client_authentication (db_objects: tenancy, python_service), ported early by
tenancy.tests.03. A partner client (`partner:<slug>`) that was ever issued a secret is a confidential client for good;
every other client value is public. Only the SHA-256 of a secret is compared, and the secrets are issued by the
operator's issue_oauth_partner_client_secret (kept SQL). Callers: auth's oauth-client-auth.ts and mcp's token route.
"""

import re
from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

PARTNER_CLIENT_PREFIX = "partner:"

# The SQL's `p_client ~ '^partner:[a-z][a-z0-9_]{1,39}$'`, matched whole.
_PARTNER_CLIENT = re.compile(r"partner:[a-z][a-z0-9_]{1,39}")

type OauthClientAuthentication = Literal["public", "authenticated", "refused"]


def _partner_slug(client: str | None) -> str | None:
  if client is None or _PARTNER_CLIENT.fullmatch(client) is None:
    return None
  return client[len(PARTNER_CLIENT_PREFIX) :]


async def oauth_client_has_secret(session: AsyncSession, client: str | None) -> bool:
  """oauth_client_has_secret(p_client): the client is a partner client and its slug holds a secret row, live or not."""
  slug = _partner_slug(client)
  if slug is None:
    return False
  return bool(await session.scalar(text("SELECT EXISTS (SELECT 1 FROM oauth_partner_client_secrets s WHERE s.slug = :slug)"), {"slug": slug}))


async def oauth_client_authentication(
  session: AsyncSession, client: str | None, client_id: str | None, client_secret_hash: str | None
) -> OauthClientAuthentication:
  """oauth_client_authentication(p_client, p_client_id, p_client_secret_hash): 'public' for a client without a secret,
  'authenticated' when the client_id is the grant's slug and the hash is one of its live secrets (not revoked, not
  expired), else 'refused'."""
  slug = _partner_slug(client)
  if slug is None or not await oauth_client_has_secret(session, client):
    return "public"
  if client_id != slug:
    return "refused"
  live = await session.scalar(
    text("""
      SELECT EXISTS (
        SELECT 1 FROM oauth_partner_client_secrets s
        WHERE s.slug = :slug AND s.secret_hash = :hash AND s.revoked_at IS NULL AND (s.expires_at IS NULL OR s.expires_at > now())
      )
    """),
    {"slug": client_id, "hash": client_secret_hash},
  )
  return "authenticated" if live else "refused"
