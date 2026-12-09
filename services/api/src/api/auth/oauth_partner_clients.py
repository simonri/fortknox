"""Partner OAuth clients (port of src/lib/auth/oauth-partner-clients.ts, ported early by auth.delta.02 from
auth.api.04): rows in oauth_partner_clients, each naming a partner platform and one callback, exact or a hardened
prefix, on the partner's own https host. Keys minted through a partner carry the client `partner:<slug>`.

Adding a partner is an INSERT, revoking one an UPDATE of revoked_at. The table's CHECK constraints hold the same
shapes as the code below, and the code checks them again, so a row that slipped past them still matches nothing.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

log = structlog.get_logger("auth/oauth-partner-clients")

type PartnerClientMatch = Literal["exact", "prefix"]


@dataclass(frozen=True, slots=True)
class PartnerClient:
  """The partner a redirect URI resolved to."""

  id: str
  slug: str
  name: str


def partner_client_value(slug: str) -> str:
  """api_keys.client of a key minted through a partner."""
  return f"partner:{slug}"


_SLUG = re.compile(r"partner:([a-z][a-z0-9_]{1,39})")
_HOST = re.compile(r"([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
# One or more plain path segments and an optional final slash: no dot segment, percent-encoding, query or fragment.
_SEGMENTS = re.compile(r"(/[A-Za-z0-9_-][A-Za-z0-9._-]*)+/?")
_REDIRECT_HOST = re.compile(r"https://([a-z0-9.-]+)(/|\Z)")

# Active rows read per host: far above any real partner, and keeps the read bounded.
ROWS_PER_HOST = 50


def partner_slug_of(client: object) -> str | None:
  """The slug behind an api_keys.client value, or None when it is not a partner's."""
  if not isinstance(client, str):
    return None
  hit = _SLUG.fullmatch(client)
  return hit.group(1) if hit else None


def redirect_uri_host(uri: str) -> str | None:
  """The host of an https redirect URI as written, or None. Read from the raw string, never through a URL parser:
  the match compares raw strings, so the host looked up must be the one the browser is sent to. Only a lower-case
  host followed by a slash or the end qualifies."""
  hit = _REDIRECT_HOST.match(uri)
  return hit.group(1) if hit else None


def partner_row_matches(uri: object, *, host: str, path: str, match: str) -> bool:
  """True when `uri` is the row's callback: exact, or under its prefix as plain path segments."""
  if not isinstance(uri, str) or not _HOST.fullmatch(host) or len(host) > 253:
    return False
  if path != "/" and not _SEGMENTS.fullmatch(path):
    return False
  origin = f"https://{host}"
  if match == "exact":
    return uri == origin + path
  if match != "prefix" or path == "/":
    return False
  base = origin + (path[:-1] if path.endswith("/") else path)
  return uri.startswith(base) and _SEGMENTS.fullmatch(uri[len(base) :]) is not None


async def find_partner_client(session: AsyncSession, uri: str) -> PartnerClient | None:
  """The partner whose active row matches `uri`: exact rows before prefixes, a longer path before a shorter one,
  then the older row. Raises when the table cannot be read, so the caller decides how to fail."""
  host = redirect_uri_host(uri)
  if not host:
    return None
  rows = (
    await session.execute(
      text("""
        SELECT id, slug, name, host, path, match, created_at FROM oauth_partner_clients
         WHERE host = :host AND revoked_at IS NULL ORDER BY created_at LIMIT :n
      """),
      {"host": host, "n": ROWS_PER_HOST},
    )
  ).all()
  hits = [r for r in rows if partner_row_matches(uri, host=r.host, path=r.path, match=r.match)]
  hits.sort(key=lambda r: (r.match != "exact", -len(r.path), r.created_at))
  if not hits:
    return None
  return PartnerClient(id=str(hits[0].id), slug=hits[0].slug, name=hits[0].name)


async def partner_client_names(session: AsyncSession, slugs: Iterable[str]) -> dict[str, str]:
  """The names the records give keys minted through partners, by slug: the newest row of each slug, revoked rows
  included, so a revoked partner's old keys keep their name. A slug without a row, or a failed read, is left out."""
  wanted = list(dict.fromkeys(slugs))
  names: dict[str, str] = {}
  if not wanted:
    return names
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text("SELECT slug, name FROM oauth_partner_clients WHERE slug = ANY(:slugs) ORDER BY created_at DESC LIMIT :n"),
          {"slugs": wanted, "n": ROWS_PER_HOST * len(wanted)},
        )
      ).all()
  except Exception as e:
    log.warning("partner client names read failed", error=repr(e))
    return names
  for row in rows:
    if row.slug not in names and isinstance(row.name, str) and row.name.strip():
      names[row.slug] = row.name.strip()
  return names
