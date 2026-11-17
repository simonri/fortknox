"""Supplier auto-matching for extracted documents: inbox items, uploads, MCP (port of src/lib/suppliers/match-supplier.ts).

Every extraction path resolves the extracted supplier the same way: org_number, then vat_number, then name. The
extractor leaves orgNumber null unless the document carries a real Swedish organisationsnummer, so a foreign supplier
("ADOBE SYSTEMS SOFTWARE IRELAND LTD", IE6364992H) is found by its momsregistreringsnummer in suppliers.vat_number.

Matching is best-effort and never raises: a failed lookup leaves the item unmatched for the user to link by hand, it
does not fail the upload. Each statement runs in a savepoint (api.accounts.ops.attempt), so a refused lookup leaves the
caller's transaction usable, as each supabase-js call was a request of its own.
"""

import re
from dataclasses import dataclass
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.bookkeeping.rows import pg_error_message
from api.common.invariants.org_number import org_number_key
from api.common.logger import create_logger

__all__ = [
  "ResolvedSupplierIdentity",
  "SupplierIdentity",
  "SupplierMatch",
  "SupplierMatchKey",
  "match_supplier_by_identity",
  "match_supplier_id",
  "supplier_identity_from",
  "vat_number_key",
  "vat_numbers_match",
]

_log = create_logger("match-supplier")

# How a match was found. Callers log this; it is not persisted.
SupplierMatchKey = Literal["org_number", "vat_number", "name"]


@dataclass(frozen=True, slots=True)
class SupplierIdentity:
  """The extracted identity to resolve; any field may be absent."""

  org_number: str | None = None
  vat_number: str | None = None
  name: str | None = None


class ResolvedSupplierIdentity(TypedDict):
  """The same shape with every key present: what `supplier_identity_from` guarantees (the TS's camelCase keys)."""

  orgNumber: str | None
  vatNumber: str | None
  name: str | None


@dataclass(frozen=True, slots=True)
class SupplierMatch:
  supplier_id: str
  matched_on: SupplierMatchKey


_NON_ALNUM = re.compile(r"[^A-Z0-9]")
# The ISO country code an EU VAT number leads with, when present.
_COUNTRY_PREFIX = re.compile(r"^[A-Z]{2}(?=[0-9])")
_LIKE_META = re.compile(r"[\\%_]")


def vat_number_key(raw: str | None) -> str | None:
  """Canonical key for a VAT registration number: the uppercased alphanumerics ("SE 556012-5790 01" and
  "se556012579001" are one key). None for values too short to be an identifier ("SE", "VAT", "-"), which keeps junk in
  the column from matching other junk."""
  if not raw:
    return None
  key = _NON_ALNUM.sub("", raw.upper())
  return key if len(key) >= 6 else None


def _without_country_prefix(key: str) -> str | None:
  return key[2:] if _COUNTRY_PREFIX.search(key) else None


def vat_numbers_match(a: str | None, b: str | None) -> bool:
  """True when two VAT numbers denote the same registration.

  Beyond canonical equality this accepts the prefix-vs-no-prefix pair ("SE556012579001" vs "556012579001"). The
  relaxation only fires when exactly ONE side carries a prefix, so IE6364992H and SE6364992H stay distinct."""
  key_a = vat_number_key(a)
  key_b = vat_number_key(b)
  if not key_a or not key_b:
    return False
  if key_a == key_b:
    return True
  bare_a = _without_country_prefix(key_a)
  bare_b = _without_country_prefix(key_b)
  if bare_a and not bare_b:
    return bare_a == key_b
  if bare_b and not bare_a:
    return bare_b == key_a
  return False


def _message(error: Exception) -> str:
  return pg_error_message(error) if isinstance(error, DBAPIError) else str(error)


def escape_like_pattern(value: str) -> str:
  """Escape the LIKE metacharacters before a name goes into ILIKE, so "100 % Solutions" or "Foo_Bar" is not a
  wildcard pattern."""
  return _LIKE_META.sub(lambda m: "\\" + m.group(0), value)


def _postgrest_ilike(pattern: str) -> str:
  """The pattern as PostgREST's `ilike` operator handed it to Postgres: every `*` becomes `%` (supabase-js
  `.ilike()` sent the value as `ilike.<pattern>`)."""
  return pattern.replace("*", "%")


async def _scan(session: AsyncSession, company_id: str, column: str, *, live_only: bool) -> list[dict[str, Any]]:
  """Every supplier of the company with `column` set (fetchAllRows over `.not(column, 'is', null)`, ordered by id).
  Raises on a refused read, as fetchAllRows threw."""
  archived = " AND archived_at IS NULL" if live_only else ""
  result = await attempt(
    session,
    f"SELECT id, {column} FROM suppliers WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND {column} IS NOT NULL{archived} ORDER BY id",
    {"c": company_id},
  )
  if result.error is not None:
    raise result.error
  return result.rows


async def _first_id(session: AsyncSession, company_id: str, where: str, value: str) -> str | None:
  """`.select('id')...limit(1).maybeSingle()`: the first row's id, or None (also when the read is refused, as the TS
  read only `data`)."""
  result = await attempt(
    session,
    f"SELECT id FROM suppliers WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND {where} LIMIT 1",
    {"c": company_id, "v": value},
  )
  row = result.first
  return str(row["id"]) if row is not None else None


async def match_supplier_by_identity(session: AsyncSession, company_id: UUID | str, identity: SupplierIdentity) -> SupplierMatch | None:
  """Resolve an extracted supplier identity to a supplier in this company, strongest key first: org_number (exact and
  unique once canonical), vat_number (exact once normalised), then name (a heuristic). None when nothing matches."""
  company = str(company_id)

  # The register holds org numbers in every spelling (form XXXXXX-XXXX, API/MCP as sent, extractor bare digits), so
  # the comparison is key-based over the suppliers that have one. Archived suppliers are skipped: a register holding
  # the same number twice (an archived hyphenated row next to its live bare replacement) resolves to the live one.
  org_key = org_number_key(identity.org_number)
  if org_key:
    try:
      rows = await _scan(session, company, "org_number", live_only=True)
      hit = next((row for row in rows if org_number_key(row["org_number"]) == org_key), None)
      if hit is not None:
        return SupplierMatch(supplier_id=str(hit["id"]), matched_on="org_number")
    except Exception as error:  # best-effort: fall through to vat_number and name
      _log.error("[match-supplier] org_number lookup failed:", {"message": _message(error)})
  elif identity.org_number:
    # Not a Swedish org number (a foreign registration number passed through agent-supplied extracted_data): only an
    # exact match can be trusted.
    found = await _first_id(session, company, "org_number = :v", identity.org_number)
    if found is not None:
      return SupplierMatch(supplier_id=found, matched_on="org_number")

  if vat_number_key(identity.vat_number):
    try:
      rows = await _scan(session, company, "vat_number", live_only=False)
      hit = next((row for row in rows if vat_numbers_match(row["vat_number"], identity.vat_number)), None)
      if hit is not None:
        return SupplierMatch(supplier_id=str(hit["id"]), matched_on="vat_number")
    except Exception as error:  # best-effort: fall through to the name lookup
      _log.error("[match-supplier] vat_number lookup failed:", {"message": _message(error)})

  if identity.name:
    found = await _first_id(session, company, "name ILIKE :v", _postgrest_ilike(escape_like_pattern(identity.name)))
    if found is not None:
      return SupplierMatch(supplier_id=found, matched_on="name")

  return None


def _str(value: Any) -> str | None:
  return value if isinstance(value, str) and value.strip() != "" else None


def supplier_identity_from(raw: Any) -> ResolvedSupplierIdentity:
  """Read a supplier identity out of a loosely-typed `extracted_data.supplier` blob. `organizationNumber` is accepted
  alongside the schema's `orgNumber` because the MCP inbox resolver has always read that spelling."""
  supplier = raw if isinstance(raw, dict) else {}
  return {
    "orgNumber": _str(supplier.get("orgNumber")) or _str(supplier.get("organizationNumber")),
    "vatNumber": _str(supplier.get("vatNumber")),
    "name": _str(supplier.get("name")),
  }


async def match_supplier_id(session: AsyncSession, company_id: UUID | str, identity: SupplierIdentity) -> str | None:
  """Convenience wrapper for the call sites that only persist the id."""
  match = await match_supplier_by_identity(session, company_id, identity)
  return match.supplier_id if match is not None else None
