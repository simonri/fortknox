# ruff: noqa: E501 (the reads keep their statements on single lines)
"""Counterpart resolver, the directory: the shared knowledge of what a bank string means, consulted before any model
call (port of src/lib/parties/resolver/directory.ts, ported early by parties.api.01).

Two layers. The seed (directory_seed) ships with the code and is matched on whole tokens of the pre-cleaned text,
longest pattern first. The table counterparty_directory holds readings promoted from two or more companies, keyed by
the alias key, a giro number or a domain. Both are brand level: the table never holds a person, and never holds a
reading only one company produced. The table is read and written across companies (Accounted's service-role client):
it has no company column.
"""

import re
from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING, Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
  from api.parties.resolver.preclean import Precleaned

from api.common.js_regex import js_re
from api.parties.directory_seed import DIRECTORY_SEED, DirectoryEntry
from api.workspace import service as workspace_service

SEED_CONFIDENCE = 0.95
PROMOTED_CONFIDENCE = 0.9
GIRO_CONFIDENCE = 0.98
PROMOTION_MIN_COMPANIES = 2
PROMOTABLE_KINDS = frozenset({"merchant", "authority", "bank", "rail"})

_RE_SPECIALS = js_re(r"[.*+?^${}()|[\]\\/]")
_NOT_TOKEN = js_re(r"[^a-z0-9åäöé]+")


def _escape_re(s: str) -> str:
  return _RE_SPECIALS.sub(lambda m: "\\" + m.group(0), s)


def _fold(s: str) -> str:
  # s.toLowerCase().replace(/[^a-z0-9åäöé]+/g, ' ').trim(): the replacement leaves only tokens and single spaces.
  return _NOT_TOKEN.sub(" ", s.lower()).strip(" ")


@dataclass(frozen=True, slots=True)
class _CompiledPattern:
  re: re.Pattern[str]
  # The pattern with punctuation folded to spaces, tested against the text folded the same way.
  spaced: re.Pattern[str]
  entry: DirectoryEntry


@cache
def _compile() -> tuple[_CompiledPattern, ...]:
  all_patterns = [(pattern.lower(), entry) for entry in DIRECTORY_SEED for pattern in entry.patterns]
  # Array.prototype.sort is stable: equal lengths keep the seed order.
  all_patterns.sort(key=lambda p: -len(p[0]))
  return tuple(
    _CompiledPattern(
      re=js_re(f"(?:^|[^a-z0-9åäöé]){_escape_re(pattern)}(?=$|[^a-z0-9åäöé])", "i"),
      spaced=js_re(f"(?:^|\\s){_escape_re(_fold(pattern))}(?=$|\\s)"),
      entry=entry,
    )
    for pattern, entry in all_patterns
  )


def match_seed_text(text: str) -> DirectoryEntry | None:
  """The seed entry whose pattern occurs as whole tokens in the text, longest first."""
  t = text.lower()
  f = _fold(text)
  for compiled in _compile():
    if compiled.re.search(t) or compiled.spaced.search(f):
      return compiled.entry
  return None


@dataclass(slots=True)
class DirectoryMatch:
  key: str
  name: str
  kind: str
  country: str | None
  what: str | None
  rail: str | None
  logo_domain: str | None
  confidence: float
  source: str


@cache
def _giros() -> dict[str, DirectoryEntry]:
  index: dict[str, DirectoryEntry] = {}
  for entry in DIRECTORY_SEED:
    for g in entry.giro:
      index[g] = entry
  return index


def _from_entry(entry: DirectoryEntry, key: str, confidence: float) -> DirectoryMatch:
  return DirectoryMatch(
    key=key,
    name=entry.name,
    kind=entry.kind,
    country=entry.country,
    what=entry.what,
    rail=None,
    logo_domain=entry.logo_domain,
    confidence=confidence,
    source="seed",
  )


def match_seed(pre: "Precleaned") -> DirectoryMatch | None:
  """Seed lookup for a pre-cleaned string: a giro number settles it outright; then the sub-merchant of a facilitator
  string, the cleaned text, the payment-file payee and the domain are tried in that order."""
  if pre.giro:
    g = _giros().get(pre.giro.value)
    if g is not None:
      return _from_entry(g, f"{pre.giro.scheme}:{pre.giro.value}", GIRO_CONFIDENCE)
  for t in (s for s in (pre.sub_merchant, pre.text, pre.lb_payee, pre.domain) if s):
    entry = match_seed_text(t)
    if entry is not None:
      return _from_entry(entry, pre.alias_key, SEED_CONFIDENCE)
  return None


def directory_keys_for(pre: "Precleaned") -> list[str]:
  keys = [pre.alias_key]
  if pre.giro:
    keys.append(f"{pre.giro.scheme}:{pre.giro.value}")
  if pre.domain:
    keys.append(f"domain:{pre.domain}")
  return keys


def _key_order(k: str) -> int:
  return 0 if k.startswith(("bg:", "pg:")) else 1 if k.startswith("domain:") else 2


def _number(v: Any) -> float:
  try:
    f = float(v)
  except (TypeError, ValueError):
    return 0.0
  return 0.0 if f != f else f


_LOOKUP = "SELECT directory_key, display_name, kind, rail, country, what, logo_domain, source, confidence FROM counterparty_directory WHERE directory_key = ANY(CAST(:keys AS text[])) LIMIT 5"


async def lookup_directory(session: AsyncSession, pre: "Precleaned") -> DirectoryMatch | None:
  """Seed first, then the promoted table. A failed read is no hit, as the TS's `if (error || !data?.length)`."""
  seed = match_seed(pre)
  if seed is not None:
    return seed
  try:
    async with session.begin_nested():
      rows = [dict(r) for r in (await session.execute(text(_LOOKUP), {"keys": directory_keys_for(pre)})).mappings()]
  except DBAPIError:
    return None
  if not rows:
    return None
  # Prefer the most specific key: giro, then domain, then the alias key.
  rows.sort(key=lambda r: _key_order(r["directory_key"]))
  r = rows[0]
  return DirectoryMatch(
    key=r["directory_key"],
    name=r["display_name"],
    kind=r["kind"],
    country=r["country"],
    what=r["what"],
    rail=r["rail"],
    logo_domain=r["logo_domain"],
    confidence=min(_number(r["confidence"]) or PROMOTED_CONFIDENCE, PROMOTED_CONFIDENCE),
    source=r["source"],
  )


@dataclass(frozen=True, slots=True)
class PromotionCandidate:
  alias_key: str
  display_name: str
  kind: str
  rail: str | None
  country: str | None
  what: str | None


_SHARED = "SELECT company_id FROM counterparty_aliases WHERE alias_key = :k AND display_name = :n AND band = 'link' AND superseded_at IS NULL LIMIT 50"
_UPSERT = """
  INSERT INTO counterparty_directory (directory_key, display_name, kind, rail, country, what, source, company_count, confidence)
  VALUES (:k, :n, :kind, :rail, :country, :what, 'promoted', :count, :confidence)
  ON CONFLICT (directory_key) DO UPDATE SET
    display_name = EXCLUDED.display_name, kind = EXCLUDED.kind, rail = EXCLUDED.rail, country = EXCLUDED.country,
    what = EXCLUDED.what, source = EXCLUDED.source, company_count = EXCLUDED.company_count, confidence = EXCLUDED.confidence
"""


async def promote_if_shared(session: AsyncSession, c: PromotionCandidate) -> bool:
  """Promote a model reading to the shared directory once the same name came out of the same key in enough
  companies. Counts live alias rows across the fleet, so a reading stays private to one company until another company
  independently produced it.

  Only companies that pool count (Inställningar, Datadelning och AI, on by default): a company that opted out never
  makes a reading shared. When the opt-outs cannot be read, nothing is promoted."""
  if c.kind not in PROMOTABLE_KINDS:
    return False
  try:
    async with session.begin_nested():
      company_ids = (await session.execute(text(_SHARED), {"k": c.alias_key, "n": c.display_name})).scalars().all()
  except DBAPIError:
    return False
  companies = {str(i) for i in company_ids}
  try:
    async with session.begin_nested():
      companies -= await workspace_service.companies_with_pooling_off(session, sorted(companies))
  except Exception:
    return False
  if len(companies) < PROMOTION_MIN_COMPANIES:
    return False
  values = {"k": c.alias_key, "n": c.display_name, "kind": c.kind, "rail": c.rail, "country": c.country, "what": c.what, "count": len(companies)}
  try:
    async with session.begin_nested():
      await session.execute(text(_UPSERT), {**values, "confidence": PROMOTED_CONFIDENCE})
  except DBAPIError:
    return False
  return True
