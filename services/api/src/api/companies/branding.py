"""Brand resolution for white-label domains (ports of src/lib/branding/resolve.ts, team-brands.ts and request-brand.ts:
the resolvers and the cache ported early by tenancy.api.01, the chrome/colour helpers and the request brand by
tenancy.api.02).

Resolvers against the small `brands` table:

  - resolve_brand_by_host(host):        what the screen shows (the request host)
  - resolve_brand_for_company(id):      what outbound artifacts carry, via companies.team_id -> brands.team_id
  - resolve_brand_for_team(team_id):    a byrå team's brand (brands.team_id is unique)
  - resolve_brands_for_teams(ids):      the (domain, app name) of several teams' brands at once

They bypass tenancy by design (anonymous visitors on a brand domain need the brand before login), so with no session
given they read through a session of their own (Accounted's cookieless service client). Results are cached
in-memory per key for 60 s; unknown hosts and brandless companies are cached too. A failed lookup is not cached.
"""

import math
import re
import time
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db.postgres import AsyncSessionMaker
from api.common.zod import js_trim
from api.money import js_math_round
from api.settings import settings


@dataclass(frozen=True, slots=True)
class Brand:
  """Brand: the mirror of a public.brands row (a byrå team's white label)."""

  id: str
  team_id: str
  domain: str
  app_name: str
  logo_url: str | None
  brand_color: str
  chrome_color: str | None
  font_key: str
  support_email: str
  auth_email_from: str | None
  sender_domain: str | None
  sender_domain_status: Literal["unverified", "pending", "verified", "failed"]
  resend_domain_id: str | None
  # 'invite_only' arms the signup gate.
  signup_mode: Literal["open", "invite_only"] = "open"
  # Square tab icon; the layout prefers it over logo_url for rel="icon".
  favicon_url: str | None = None


CACHE_TTL_SECONDS = 60.0

_cache: dict[str, tuple[Brand | None, float]] = {}

_sessionmaker: AsyncSessionMaker | None = None


class _NoSession(Exception):
  """Tests without a session: Accounted's service client had no database under NODE_ENV=test either."""


@asynccontextmanager
async def _reader(session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
  global _sessionmaker
  if session is not None:
    yield session
    return
  if settings.is_testing():
    raise _NoSession
  if _sessionmaker is None:
    from api.common.db.postgres import create_async_sessionmaker
    from api.postgres import create_async_engine

    _sessionmaker = create_async_sessionmaker(create_async_engine("app"))
  async with _sessionmaker() as own:
    yield own


def _read_cache(key: str) -> tuple[Brand | None] | None:
  entry = _cache.get(key)
  if entry is None:
    return None
  if entry[1] <= time.monotonic():
    del _cache[key]
    return None
  return (entry[0],)


def _write_cache(key: str, value: Brand | None) -> None:
  _cache[key] = (value, time.monotonic() + CACHE_TTL_SECONDS)


def clear_brand_cache() -> None:
  """Drop every cached resolution (the writes of the brand settings routes call it, as do tests)."""
  _cache.clear()
  _team_ref_cache.clear()


def _map_row(row: Any) -> Brand:
  return Brand(
    id=str(row.id),
    team_id=str(row.team_id),
    domain=row.domain,
    app_name=row.app_name,
    logo_url=row.logo_url,
    favicon_url=row.favicon_url,
    brand_color=row.brand_color,
    chrome_color=row.chrome_color,
    font_key=row.font_key,
    support_email=row.support_email,
    auth_email_from=row.auth_email_from,
    sender_domain=row.sender_domain,
    sender_domain_status=row.sender_domain_status,
    resend_domain_id=row.resend_domain_id,
    # Anything but the explicit invite_only value reads as 'open'.
    signup_mode="invite_only" if row.signup_mode == "invite_only" else "open",
  )


def normalize_host(host: str) -> str:
  """A Host header value in the shape stored in brands.domain: lowercase hostname, no port, no trailing dot."""
  h = js_trim(host).lower()
  colon = h.find(":")
  if colon != -1:
    h = h[:colon]
  return h.rstrip(".")


@dataclass(frozen=True, slots=True)
class BrandLookup:
  brand: Brand | None
  lookup_failed: bool


async def resolve_brand_result_by_host(host: str, *, session: AsyncSession | None = None) -> BrandLookup:
  """Brand resolution that tells "this host has no brand" apart from "the lookup itself failed", for callers that
  enforce a security decision on the result."""
  normalized = normalize_host(host)
  if not normalized:
    return BrandLookup(None, False)
  key = f"host:{normalized}"
  hit = _read_cache(key)
  if hit is not None:
    return BrandLookup(hit[0], False)
  try:
    async with _reader(session) as reader:
      row = (await reader.execute(text("SELECT * FROM brands WHERE domain = :d"), {"d": normalized})).one_or_none()
  except _NoSession:
    return BrandLookup(None, False)
  except Exception:
    return BrandLookup(None, True)
  brand = _map_row(row) if row is not None else None
  _write_cache(key, brand)
  return BrandLookup(brand, False)


async def resolve_brand_by_host(host: str, *, session: AsyncSession | None = None) -> Brand | None:
  """The brand serving `host`, or None for unknown hosts (the canonical domain included)."""
  return (await resolve_brand_result_by_host(host, session=session)).brand


async def resolve_brand_for_company(company_id: UUID | str, *, session: AsyncSession | None = None) -> Brand | None:
  """The brand a company's outbound artifacts carry; None when the company does not exist, has no team, or its team
  has no brand. Host-independent and cron-safe."""
  if not company_id:
    return None
  key = f"company:{company_id}"
  hit = _read_cache(key)
  if hit is not None:
    return hit[0]
  try:
    async with _reader(session) as reader:
      team_id = (await reader.execute(text("SELECT team_id FROM companies WHERE id = CAST(:c AS uuid)"), {"c": str(company_id)})).scalar_one_or_none()
      if team_id is None:
        _write_cache(key, None)
        return None
      row = (await reader.execute(text("SELECT * FROM brands WHERE team_id = :t"), {"t": team_id})).one_or_none()
  except _NoSession:
    return None
  except Exception:
    return None
  brand = _map_row(row) if row is not None else None
  _write_cache(key, brand)
  return brand


async def resolve_brand_for_team(team_id: UUID | str, *, session: AsyncSession | None = None) -> Brand | None:
  """The brand owned by a team, or None for a brandless team."""
  if not team_id:
    return None
  key = f"team:{team_id}"
  hit = _read_cache(key)
  if hit is not None:
    return hit[0]
  try:
    async with _reader(session) as reader:
      row = (await reader.execute(text("SELECT * FROM brands WHERE team_id = CAST(:t AS uuid)"), {"t": str(team_id)})).one_or_none()
  except _NoSession:
    return None
  except Exception:
    return None
  brand = _map_row(row) if row is not None else None
  _write_cache(key, brand)
  return brand


# ── team-brands.ts ───────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class TeamBrandRef:
  domain: str
  app_name: str


_team_ref_cache: dict[str, tuple[TeamBrandRef | None, float]] = {}


async def resolve_brands_for_teams(team_ids: Iterable[UUID | str | None], *, session: AsyncSession | None = None) -> dict[str, TeamBrandRef]:
  """Each given team's brand (domain, app name), teams without a brand left out. One query for the cache misses; a
  failed read answers with what the cache had (best effort: callers treat a missing entry as "no brand")."""
  now = time.monotonic()
  result: dict[str, TeamBrandRef] = {}
  misses: list[str] = []
  for team_id in dict.fromkeys(str(t) for t in team_ids if t):
    entry = _team_ref_cache.get(team_id)
    if entry is not None and entry[1] > now:
      if entry[0] is not None:
        result[team_id] = entry[0]
      continue
    misses.append(team_id)
  if not misses:
    return result
  try:
    async with _reader(session) as reader:
      rows = (
        await reader.execute(
          text("SELECT team_id::text AS team_id, domain, app_name FROM brands WHERE team_id::text IN :ids").bindparams(bindparam("ids", expanding=True)),
          {"ids": misses},
        )
      ).all()
  except Exception:
    return result
  found = {row.team_id: TeamBrandRef(row.domain, row.app_name) for row in rows}
  expires_at = time.monotonic() + CACHE_TTL_SECONDS
  for team_id in misses:
    value = found.get(team_id)
    _team_ref_cache[team_id] = (value, expires_at)
    if value is not None:
      result[team_id] = value
  return result


# ── request-brand.ts ─────────────────────────────────────────────────────────────────────────────────────────

# Local development override: host-based resolution can never brand localhost, so FORTKNOX_BRAND_DEV_DOMAIN=<domain>
# makes the literal local hosts render that brand. Guarded on those hosts, so it can never rebrand a real domain.
LOCAL_DEV_HOSTS = frozenset({"localhost", "127.0.0.1"})


async def resolve_request_brand(host: str | None, *, session: AsyncSession | None = None) -> Brand | None:
  """The brand serving a request with this Host header, or None on default/unknown hosts."""
  if not host:
    return None
  dev_domain = settings.BRAND_DEV_DOMAIN
  if dev_domain and normalize_host(host) in LOCAL_DEV_HOSTS:
    return await resolve_brand_by_host(dev_domain, session=session)
  return await resolve_brand_by_host(host, session=session)


async def get_request_app_name(host: str | None, *, session: AsyncSession | None = None) -> str:
  """The app name a request should display: its host's brand name, else get_branding()'s."""
  from api.companies.branding_config import get_branding

  brand = await resolve_request_brand(host, session=session)
  return brand.app_name if brand is not None else get_branding().app_name


# ── Chrome derivation and the contrast guardrail ─────────────────────────────────────────────────────────────

HEX_COLOR_RE = re.compile(r"#[0-9A-Fa-f]{6}")

# Deep chrome tone bounds: keep the brand hue, clamp saturation to 30-35% and lightness to 15-17%.
CHROME_SATURATION_MIN = 0.3
CHROME_SATURATION_MAX = 0.35
CHROME_LIGHTNESS_MIN = 0.15
CHROME_LIGHTNESS_MAX = 0.17

# Below this saturation the hue carries no information (pure grays report hue 0), so near-achromatic brand colors
# keep their neutrality instead of being tinted red.
ACHROMATIC_SATURATION_THRESHOLD = 0.05


def _clamp(value: float, low: float, high: float) -> float:
  return min(max(value, low), high)


def hex_to_hsl(hex_color: str) -> tuple[float, float, float]:
  """(h in degrees, s and l as 0-1 fractions); raises ValueError("Invalid hex color: ...") on anything but #rrggbb."""
  trimmed = js_trim(hex_color)
  if not HEX_COLOR_RE.fullmatch(trimmed):
    raise ValueError(f"Invalid hex color: {hex_color}")
  value = trimmed[1:]
  r = int(value[0:2], 16) / 255
  g = int(value[2:4], 16) / 255
  b = int(value[4:6], 16) / 255
  high, low = max(r, g, b), min(r, g, b)
  lightness = (high + low) / 2
  d = high - low
  h = 0.0
  s = 0.0
  if d != 0:
    s = d / (1 - abs(2 * lightness - 1))
    if high == r:
      h = math.fmod((g - b) / d, 6)
    elif high == g:
      h = (b - r) / d + 2
    else:
      h = (r - g) / d + 4
    h *= 60
    if h < 0:
      h += 360
  return h, s, lightness


def hsl_to_hex(h: float, s: float, lightness: float) -> str:
  """HSL (h in degrees, s/l as 0-1 fractions) to #rrggbb."""
  c = (1 - abs(2 * lightness - 1)) * s
  hp = h / 60
  x = c * (1 - abs(math.fmod(hp, 2) - 1))
  r1 = g1 = b1 = 0.0
  if hp < 1:
    r1, g1 = c, x
  elif hp < 2:
    r1, g1 = x, c
  elif hp < 3:
    g1, b1 = c, x
  elif hp < 4:
    g1, b1 = x, c
  elif hp < 5:
    r1, b1 = x, c
  else:
    r1, b1 = c, x
  m = lightness - c / 2

  def to_hex(v: float) -> str:
    return format(int(js_math_round((v + m) * 255)), "x").rjust(2, "0")

  return f"#{to_hex(r1)}{to_hex(g1)}{to_hex(b1)}"


def derive_chrome_color(brand_color_hex: str) -> str:
  """The deep chrome tone of a brand color: same hue, saturation clamped to [30%, 35%] (near-achromatic colors stay
  achromatic), lightness to [15%, 17%]. Deterministic; raises on invalid hex."""
  h, s, lightness = hex_to_hsl(brand_color_hex)
  chrome_s = s if s < ACHROMATIC_SATURATION_THRESHOLD else _clamp(s, CHROME_SATURATION_MIN, CHROME_SATURATION_MAX)
  chrome_l = _clamp(lightness, CHROME_LIGHTNESS_MIN, CHROME_LIGHTNESS_MAX)
  return hsl_to_hex(h, chrome_s, chrome_l)


def get_effective_chrome(brand_color: str, chrome_color: str | None) -> str:
  """The chrome a brand renders with: the explicit ops override when set, else the derived tone."""
  return chrome_color if chrome_color is not None else derive_chrome_color(brand_color)


def is_brand_color_accessible(hex_color: str) -> bool:
  """Whether white text on the color clears WCAG 2.2 AA for normal text (4.5:1). Invalid hex is False, never an
  error."""
  from api.invoices import service as invoices

  trimmed = js_trim(hex_color)
  if not HEX_COLOR_RE.fullmatch(trimmed):
    return False
  return invoices.get_contrast_ratio("#ffffff", trimmed) >= 4.5
