"""The per-company system-auth (ombud grant) state in skatteverket_company_connections
(src/extensions/general/skatteverket/lib/connection-store.ts). The callers enforce who may ask; every write is kept at once,
as the TS's service client autocommitted."""

import json
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from sqlalchemy import RowMapping, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.common.dates import today_iso_stockholm
from api.common.invariants.org_number import to_redovisare12
from api.common.logger import create_logger
from api.companies.entity_type import parse_entity_type
from api.skatteverket.skattekonto_client import SKATTEKONTO_AUDIT_ENDPOINTS
from api.skatteverket.token_store import written

log = create_logger("skatteverket-connection-store")

type SkvEnvironment = Literal["test", "production"]
type SkvBehorighet = Literal["lasombud", "moms_ombud"]
type GrantStatus = Literal["unknown", "granted", "denied", "error"]
type ConnectionStatus = Literal["pending", "partial", "verified", "revoked", "error"]


@dataclass(frozen=True, slots=True)
class SkvCompanyConnection:
  id: str
  company_id: str
  environment: SkvEnvironment
  org_number: str
  status: ConnectionStatus
  lasombud_status: GrantStatus
  lasombud_checked_at: datetime | None
  moms_ombud_status: GrantStatus
  moms_ombud_checked_at: datetime | None
  verified_at: datetime | None
  last_probe_at: datetime | None
  last_probe_detail: dict[str, Any] | None
  last_error: str | None
  created_at: datetime
  """The company's opt-in for THIS org number (reset when the number changes): a grant counts only when it was signed on or
  after this day, or is proven (grant_counts_for in ombud_client.py)."""


_COLUMNS = ", ".join(field.name for field in fields(SkvCompanyConnection))


def _connection(row: RowMapping) -> SkvCompanyConnection:
  return SkvCompanyConnection(**{**dict(row), "id": str(row["id"]), "company_id": str(row["company_id"])})


async def get_connection_or_raise(session: AsyncSession, company_id: str, environment: SkvEnvironment) -> SkvCompanyConnection | None:
  """The company's connection row, None when it has none. A failed read raises: a caller that decides or writes grant state
  must not mistake it for "no row" (that would move the opt-in day to today, or overwrite a granted row)."""
  try:
    async with session.begin_nested():
      result = await session.execute(
        text(f"SELECT {_COLUMNS} FROM skatteverket_company_connections WHERE company_id = :c AND environment = :e"), {"c": company_id, "e": environment}
      )
      row = result.mappings().first()
  except DBAPIError as e:
    raise RuntimeError(f"skatteverket_company_connections read failed: {pg_error_message(e)}") from e
  return _connection(row) if row else None


async def get_connection(session: AsyncSession, company_id: str, environment: SkvEnvironment) -> SkvCompanyConnection | None:
  """get_connection_or_raise for display and read-auth paths: a failed read is "no row"."""
  try:
    return await get_connection_or_raise(session, company_id, environment)
  except Exception as err:
    log.warn("getConnection failed", {"companyId": company_id, "environment": environment, "error": str(err)})
    return None


def _aggregate_status(lasombud: GrantStatus, moms_ombud: GrantStatus) -> ConnectionStatus:
  states = (lasombud, moms_ombud)
  granted = states.count("granted")
  if granted == len(states):
    return "verified"
  if granted:
    return "partial"
  if "error" in states:
    return "error"
  return "pending"


@dataclass(frozen=True, slots=True)
class GrantProbe:
  """One behörighet's outcome. `reason` is stored with the detail for the settings panel (predates_opt_in)."""

  status: GrantStatus
  detail: str | None = None
  reason: str | None = None

  def stored(self) -> dict[str, Any]:
    return {"status": self.status, **({"detail": self.detail} if self.detail is not None else {}), **({"reason": self.reason} if self.reason else {})}


def _stored_detail(
  previous_status: GrantStatus, previous: dict[str, Any] | None, following: GrantStatus, probe: GrantProbe | None, reopened: bool
) -> dict[str, Any] | None:
  """The detail stored for one behörighet. A grant that was there on this opt-in and is not any more is marked 'withdrawn',
  and the mark stays while it is not granted: the register answers a withdrawn grant and one it has not registered yet the
  same way, so the mark is what tells them apart. A grant clears it, and so does a new deep link (`reopened`); a reason the
  probe gives itself wins."""
  kept = probe.stored() if probe else previous
  if not kept:
    return None
  was_granted = previous_status == "granted" or (previous or {}).get("reason") == "withdrawn"
  if was_granted and following != "granted" and not reopened and not (probe and probe.reason):
    return {**kept, "reason": "withdrawn"}
  if kept.get("reason") != "withdrawn":
    return kept
  return {key: value for key, value in kept.items() if key != "reason"}


async def record_probe_result(
  session: AsyncSession,
  *,
  company_id: str,
  environment: SkvEnvironment,
  org_number: str,
  created_by: str | None = None,
  lasombud: GrantProbe | None = None,
  moms_ombud: GrantProbe | None = None,
  error: str | None = None,
  reopened: bool = False,
) -> SkvCompanyConnection | None:
  """Persist a probe outcome. A transient error never downgrades a granted behörighet; only an explicit 'denied' does.
  `reopened`: the company opened the deep link again, so a withdrawn grant is awaited anew."""
  try:
    stored = await get_connection_or_raise(session, company_id, environment)
  except Exception as err:
    # Writing blind could turn a granted row into 'error' or reset its opt-in: record nothing.
    log.error("recordProbeResult: connection read failed; nothing recorded", err, {"companyId": company_id, "environment": environment})  # noqa: TRY400
    return None
  now = datetime.now(UTC)
  # A row is the opt-in for ONE org number: for another number nothing recorded for the old one carries over, so a grant
  # the previous number's owner signed is never inherited.
  org_number_changed = stored is not None and stored.org_number != org_number
  existing = None if org_number_changed else stored

  def next_grant(previous: GrantStatus, probe: GrantProbe | None) -> GrantStatus:
    if probe is None or (probe.status == "error" and previous == "granted"):
      return previous
    return probe.status

  previous_lasombud: GrantStatus = existing.lasombud_status if existing else "unknown"
  previous_moms: GrantStatus = existing.moms_ombud_status if existing else "unknown"
  lasombud_status = next_grant(previous_lasombud, lasombud)
  moms_status = next_grant(previous_moms, moms_ombud)
  status = _aggregate_status(lasombud_status, moms_status)
  previous_detail = (existing.last_probe_detail if existing else None) or {}
  row: dict[str, Any] = {
    "company_id": company_id,
    "environment": environment,
    "org_number": org_number,
    "status": status,
    "lasombud_status": lasombud_status,
    "moms_ombud_status": moms_status,
    "last_probe_at": now,
    # A behörighet this probe did not ask about keeps its detail, as it keeps its status.
    "last_probe_detail": json.dumps(
      {
        "lasombud": _stored_detail(previous_lasombud, previous_detail.get("lasombud"), lasombud_status, lasombud, reopened),
        "moms_ombud": _stored_detail(previous_moms, previous_detail.get("moms_ombud"), moms_status, moms_ombud, reopened),
      }
    ),
    "last_error": error,
  }
  if lasombud:
    row["lasombud_checked_at"] = now
  if moms_ombud:
    row["moms_ombud_checked_at"] = now
  if created_by and existing is None:
    row["created_by"] = created_by
  if status == "verified" and not (existing and existing.verified_at):
    row["verified_at"] = now
  if org_number_changed:
    row["created_at"] = now
    if status != "verified":
      row["verified_at"] = None

  async def write() -> SkvCompanyConnection:
    values = ", ".join(f"CAST(:{column} AS jsonb)" if column == "last_probe_detail" else f":{column}" for column in row)
    updates = ", ".join(f"{column} = EXCLUDED.{column}" for column in row)
    result = await session.execute(
      text(f"""
        INSERT INTO skatteverket_company_connections ({", ".join(row)}) VALUES ({values})
        ON CONFLICT (company_id, environment) DO UPDATE SET {updates}
        RETURNING {_COLUMNS}
      """),
      row,
    )
    return _connection(result.mappings().one())

  try:
    return await written(session, write)
  except DBAPIError as e:
    log.error("recordProbeResult failed", {"error": pg_error_message(e), "companyId": company_id, "environment": environment})  # noqa: TRY400
    return None


async def mark_connection_revoked(session: AsyncSession, company_id: str, environment: SkvEnvironment) -> None:
  """Set the whole connection revoked (the user's own "Koppla från")."""

  async def write() -> None:
    await session.execute(
      text("""
        UPDATE skatteverket_company_connections SET status = 'revoked', lasombud_status = 'unknown', moms_ombud_status = 'unknown'
        WHERE company_id = :c AND environment = :e
      """),
      {"c": company_id, "e": environment},
    )

  try:
    await written(session, write)
  except DBAPIError as e:
    log.warn("markConnectionRevoked failed", {"companyId": company_id, "error": pg_error_message(e)})


@dataclass(frozen=True, slots=True)
class VerifiedCompany:
  company_id: str
  org_number: str
  created_by: str | None


async def list_verified_companies(session: AsyncSession, environment: SkvEnvironment, behorighet: SkvBehorighet) -> list[VerifiedCompany]:
  """Every company whose given behörighet is granted, for the crons (which order and cap their own work lists)."""
  column = "lasombud_status" if behorighet == "lasombud" else "moms_ombud_status"
  try:
    async with session.begin_nested():
      result = await session.execute(
        text(f"""
          SELECT company_id, org_number, created_by FROM skatteverket_company_connections
          WHERE environment = :e AND status IN ('verified', 'partial') AND {column} = 'granted' ORDER BY company_id
        """),
        {"e": environment},
      )
      rows = [VerifiedCompany(str(r.company_id), r.org_number, str(r.created_by) if r.created_by else None) for r in result]
    return await keep_rows_on_current_org_number(session, rows)
  except Exception as err:
    log.warn("listVerifiedCompanies failed", {"environment": environment, "behorighet": behorighet, "error": str(err)})
    return []


class _OnOrgNumber(Protocol):
  @property
  def company_id(self) -> str: ...
  @property
  def org_number(self) -> str: ...


def _redovisare_or_none(org_number: str | None, entity_type: str | None) -> str | None:
  if not org_number:
    return None
  try:
    return to_redovisare12(org_number, parse_entity_type(entity_type))
  except Exception:
    # An unparsable org number binds to nothing.
    return None


async def keep_rows_on_current_org_number[T: _OnOrgNumber](session: AsyncSession, rows: Sequence[T]) -> list[T]:
  """The rows whose company STILL answers for the org number the row was verified on. A system read addresses Skatteverket by
  the company's current number, so a grant recorded for another must not serve it: a tenant could otherwise verify its own
  number, then switch to one whose owner appointed the platform. Fails closed: a failed read keeps nothing."""
  if not rows:
    return []
  try:
    async with session.begin_nested():
      result = await session.execute(
        text("SELECT company_id, org_number, entity_type FROM company_settings WHERE company_id = ANY(CAST(:ids AS uuid[]))"),
        {"ids": list({row.company_id for row in rows})},
      )
      current = {str(r.company_id): _redovisare_or_none(r.org_number, r.entity_type) for r in result}
  except DBAPIError as e:
    log.warn("org-number binding check failed; no row kept", {"error": pg_error_message(e)})
    return []
  return [row for row in rows if current.get(row.company_id) == row.org_number]


async def list_connections(session: AsyncSession, environment: SkvEnvironment) -> list[SkvCompanyConnection]:
  """Every connection row of an environment, for the register sync; the caller decides what a status means."""
  try:
    async with session.begin_nested():
      result = await session.execute(
        text(f"SELECT {_COLUMNS} FROM skatteverket_company_connections WHERE environment = :e ORDER BY created_at, id"), {"e": environment}
      )
      return [_connection(row) for row in result.mappings()]
  except DBAPIError as e:
    log.warn("listConnections failed", {"environment": environment, "error": pg_error_message(e)})
    return []


type OmbudClaimStanding = Literal["clear", "unproven", "proven_twice"]
"""Where a company stands on the org number it asks the ombud connection for. 'clear': it may hold it. 'unproven': other live
companies claim the number and no member of this one has proven it, or the company does not claim it at all.
'proven_twice': this company has proven it, and so has another claimant."""


def ombud_claim_standing(company_id: str, claimants: Sequence[str], proven: Collection[str]) -> OmbudClaimStanding:
  """The one definition of who may hold the ombud connection on an org number (product decision 2026-11-08). Org numbers are
  public and may be reused, but the ombud path binds Skatteverket's access to the number: a tenant that typed a victim's
  number must never inherit the victim's grant. A sole live claimant passes; among several only the one with ownership
  proof does, and two proven claimants are both held back.

  `claimants`: the live companies whose current org number this is. `proven`: the companies with ownership proof on it."""
  if company_id not in claimants:
    return "unproven"
  if len(claimants) == 1:
    return "clear"
  proven_claimants = [claimant for claimant in claimants if claimant in proven]
  if company_id not in proven_claimants:
    return "unproven"
  return "clear" if len(proven_claimants) == 1 else "proven_twice"


@dataclass(frozen=True, slots=True)
class OmbudClaim:
  """A company and the 12-digit org number it asks the connection for."""

  company_id: str
  org_number: str


async def _find_live_claimants(session: AsyncSession) -> dict[str, list[str]]:
  """The live (non-archived) companies per org number, in 12-digit redovisare form."""
  result = await session.execute(
    text("""
      SELECT s.company_id, s.org_number, s.entity_type FROM company_settings s
      WHERE s.org_number IS NOT NULL AND NOT EXISTS (SELECT 1 FROM companies c WHERE c.id = s.company_id AND c.archived_at IS NOT NULL)
      ORDER BY s.company_id
    """)
  )
  claimants: dict[str, list[str]] = {}
  for row in result:
    redovisare = _redovisare_or_none(row.org_number, row.entity_type)
    if redovisare:
      claimants.setdefault(redovisare, []).append(str(row.company_id))
  return claimants


PROOF_ENDPOINTS: dict[SkvBehorighet, tuple[str, ...]] = {
  "lasombud": SKATTEKONTO_AUDIT_ENDPOINTS,
  "moms_ombud": ("inlamnat", "beslutat", "declaration/draft"),
}
"""The own-BankID reads that prove a person may see one behörighet's data for a number: the skattekonto reads for läsombud;
the filed VAT views and the VAT draft read for momsombud."""


async def find_companies_with_ownership_proof(session: AsyncSession, claims: Iterable[OmbudClaim], behorighet: SkvBehorighet = "lasombud") -> dict[str, str]:
  """The claims with ownership proof, each with the Swedish day of its latest one: a read of the behörighet's data for exactly
  that number, recorded against that company, that Skatteverket answered (2xx) on the own BankID session of a person who is
  still a member. Skatteverket shows a tax account only to someone who may represent its holder, so a tenant that typed
  another company's number cannot produce it. A read on the platform's own certificate proves nothing, and neither does a
  row from before auth_mode was recorded. Raises on a failed read: the callers fail closed."""
  wanted = list(claims)
  if not wanted:
    return {}
  result = await session.execute(
    text("""
      SELECT claim.company_id, proof.created_at
      FROM unnest(CAST(:companies AS uuid[]), CAST(:numbers AS text[])) AS claim (company_id, org_number)
      CROSS JOIN LATERAL (
        SELECT a.created_at FROM skatteverket_api_audit_log a
        WHERE a.company_id = claim.company_id AND a.ag_registered_id = claim.org_number AND a.auth_mode = 'user' AND a.outcome = 'ok'
          AND a.endpoint = ANY(CAST(:endpoints AS text[]))
          -- 'ok' is a 2xx for these reads; a 404 "no skattekonto" would prove nothing.
          AND a.response_status >= 200 AND a.response_status < 300
          AND EXISTS (SELECT 1 FROM company_members m WHERE m.company_id = a.company_id AND m.user_id = a.user_id)
        ORDER BY a.created_at DESC LIMIT 1
      ) AS proof
    """),
    {"companies": [c.company_id for c in wanted], "numbers": [c.org_number for c in wanted], "endpoints": list(PROOF_ENDPOINTS[behorighet])},
  )
  return {str(row.company_id): today_iso_stockholm(row.created_at) for row in result}


async def get_ombud_claim_standings(session: AsyncSession, claims: Sequence[OmbudClaim]) -> dict[str, OmbudClaimStanding]:
  """ombud_claim_standing for each claim, by company id. Proof is read only for contested numbers. Raises when a read fails,
  so no caller mistakes it for a clear claim."""
  if not claims:
    return {}
  claimants = await _find_live_claimants(session)
  contested = {claim.org_number for claim in claims if len(claimants.get(claim.org_number, [])) > 1}
  proven = await find_companies_with_ownership_proof(session, [OmbudClaim(company_id, number) for number in contested for company_id in claimants[number]])
  return {claim.company_id: ombud_claim_standing(claim.company_id, claimants.get(claim.org_number, []), proven) for claim in claims}


async def get_ombud_claim_standing(session: AsyncSession, company_id: str, org_number: str) -> OmbudClaimStanding:
  """get_ombud_claim_standings for one company."""
  return (await get_ombud_claim_standings(session, [OmbudClaim(company_id, org_number)])).get(company_id, "unproven")
