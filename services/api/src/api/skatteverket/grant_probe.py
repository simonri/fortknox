"""Verification of the ombud behörigheter (src/extensions/general/skatteverket/lib/grant-probe.ts).

Nothing tells us when a company grants the platform's org number a behörighet. The ombudsregister does, when asked: a role
present and active is granted, a 200 without it denied. Only when the register cannot be asked do two cheap reads on the
system credentials decide (the skattekonto saldo, the VAT draft of the current period).

'error' never downgrades a granted state; only an explicit 'denied' does. And only the register can GRANT: a behörighet
counts by when it was signed (grant_counts_for), which the read probes cannot see, so their 'granted' becomes 'error'."""

from dataclasses import dataclass, replace
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.common.js_json import js_number, json_parse
from api.common.logger import create_logger
from api.skatteverket.api_client import SYSTEM_AUTH, SkatteverketAuthError, SkvAuditTarget, skv_request_with_auth
from api.skatteverket.audit import SkvAuditActor
from api.skatteverket.connection_store import (
  GrantProbe,
  OmbudClaim,
  SkvBehorighet,
  SkvCompanyConnection,
  find_companies_with_ownership_proof,
  get_connection,
  get_connection_or_raise,
  record_probe_result,
)
from api.skatteverket.ombud_client import OmbudApiError, OmbudGrantClaim, grant_counts_for, grant_predates_opt_in, list_ombud_grants, summarize_grants
from api.skatteverket.resolve_auth import current_skv_environment
from api.skatteverket.skattekonto_client import get_skattekonto_base_url

log = create_logger("skatteverket-grant-probe")


def _classify_error(err: Exception) -> GrantProbe:
  if isinstance(err, SkatteverketAuthError):
    # Every other code is ours or transient: not evidence about the grant.
    return GrantProbe("denied" if err.code == "OMBUD_GRANT_MISSING" else "error", err.code)
  return GrantProbe("error", str(err))


async def _probe_lasombud(session: AsyncSession, org_number: str, actor: SkvAuditActor) -> GrantProbe:
  audit = SkvAuditTarget("system-connection/verify/lasombud", actor.company_id, actor.user_id, ag_registrerad_id=org_number)
  try:
    response = await skv_request_with_auth(session, SYSTEM_AUTH, "GET", f"/skattekonton/{org_number}/saldo", audit, base_url=get_skattekonto_base_url())
  except Exception as err:
    return _classify_error(err)
  if response.is_success:
    return GrantProbe("granted", str(response.status_code))
  try:
    felkod = (json_parse(response.text) or {}).get("felkod")
  except (ValueError, RecursionError, AttributeError):
    return GrantProbe("error", f"HTTP {response.status_code}")
  # No skattekonto registered: the authorization passed, the account's state is a separate matter.
  if felkod == 3:
    return GrantProbe("granted", "felkod 3 (inget skattekonto registrerat)")
  shown = "okänd" if felkod is None else js_number(felkod) if isinstance(felkod, int | float) else felkod
  return GrantProbe("error", f"HTTP {response.status_code}, felkod {shown}")


async def _probe_moms_ombud(session: AsyncSession, org_number: str, actor: SkvAuditActor) -> GrantProbe:
  period = today_iso_stockholm()[:7].replace("-", "")
  # No draft for the period still proves the gateway authorized us.
  audit = SkvAuditTarget(
    "system-connection/verify/moms_ombud",
    actor.company_id,
    actor.user_id,
    ag_registrerad_id=org_number,
    redovisningsperiod=period,
    ok_statuses=(404,),
  )
  try:
    response = await skv_request_with_auth(session, SYSTEM_AUTH, "GET", f"/utkast/{org_number}/{period}", audit)
  except Exception as err:
    return _classify_error(err)
  if response.is_success or response.status_code == 404:
    return GrantProbe("granted", str(response.status_code))
  return GrantProbe("error", f"HTTP {response.status_code}")


@dataclass(frozen=True, slots=True)
class RegistryProbe:
  lasombud: GrantProbe
  moms_ombud: GrantProbe
  roles: list[str]


@dataclass(frozen=True, slots=True)
class RegistryUnavailable:
  reason: str


async def probe_via_ombudsregister(
  session: AsyncSession, org_number: str, claim: OmbudGrantClaim, actor: SkvAuditActor, today: str | None = None
) -> RegistryProbe | RegistryUnavailable:
  """Ask the ombudsregister about one huvudman."""
  day = today or today_iso_stockholm()
  try:
    summary = summarize_grants(await list_ombud_grants(session, actor, huvudman=org_number), day).get(org_number)
  except Exception as err:
    reason = f"{err.code}: {err}" if isinstance(err, OmbudApiError | SkatteverketAuthError) else str(err)
    log.warn("ombudsregister lookup unavailable, falling back to service probes", {"orgNumber": org_number, "reason": reason})
    return RegistryUnavailable(reason)
  roles = summary.roles if summary else []
  if summary and roles and not summary.recognized:
    # Possibly a wrong or renamed role code on our side: 'error' never downgrades a granted row, 'denied' would.
    unknown = GrantProbe("error", f"ombudsregister: roller okända ({', '.join(roles)}); kontrollera rollkoderna (OMBUD_ROLES, SKATTEVERKET_OMBUD_ROLL_*)")
    return RegistryProbe(unknown, unknown, roles)

  def describe(key: SkvBehorighet) -> GrantProbe:
    if grant_counts_for(summary, key, claim):
      return GrantProbe("granted", f"ombudsregister: {key} aktiv {day}")
    if summary and grant_predates_opt_in(summary, key, claim):
      return GrantProbe(
        "denied",
        f"ombudsregister: {key} signerad {summary.signed_from[key]}, före kopplingen {claim.opt_in_day}, inget BankID-bevis sedan dess",
        "predates_opt_in",
      )
    return GrantProbe("denied", f"ombudsregister: {key} saknas (roller: {', '.join(roles) or 'inga'})")

  return RegistryProbe(describe("lasombud"), describe("moms_ombud"), roles)


async def _grant_claim(session: AsyncSession, company_id: str, org_number: str, opt_in_day: str) -> OmbudGrantClaim:
  """The claim a company's grants are judged on. Raises when the proof cannot be read: the callers fail closed."""
  claims = [OmbudClaim(company_id, org_number)]
  lasombud = await find_companies_with_ownership_proof(session, claims, "lasombud")
  moms = await find_companies_with_ownership_proof(session, claims, "moms_ombud")
  return OmbudGrantClaim(opt_in_day, {"lasombud": lasombud.get(company_id), "moms_ombud": moms.get(company_id)})


def _cannot_grant(probe: GrantProbe) -> GrantProbe:
  """A read probe proves access but not WHEN the grant was signed."""
  if probe.status != "granted":
    return probe
  return GrantProbe("error", f"{probe.detail}; signeringsdag okänd utan ombudsregistret")


@dataclass(frozen=True, slots=True)
class GrantProbeResult:
  """`source`: 'registry' when the ombudsregister answered, 'service' when the read probes decided."""

  connection: SkvCompanyConnection | None
  lasombud: GrantProbe
  moms_ombud: GrantProbe
  source: Literal["registry", "service"]


async def probe_company_grants(session: AsyncSession, company_id: str, org_number: str, created_by: str | None = None) -> GrantProbeResult:
  """Verify both behörigheter for a company (its 12-digit org number) and persist the outcome. `created_by` is the user who
  asked; without one the probe calls are audited as system calls."""
  # A first check, or a changed org number, opts in today. A failed read raises before anything is asked or recorded.
  stored = await get_connection_or_raise(session, company_id, current_skv_environment())
  opt_in_day = today_iso_stockholm(stored.created_at if stored and stored.org_number == org_number else None)
  actor = SkvAuditActor(company_id, created_by)
  registry = await probe_via_ombudsregister(session, org_number, await _grant_claim(session, company_id, org_number, opt_in_day), actor)
  source: Literal["registry", "service"]
  if isinstance(registry, RegistryProbe):
    lasombud, moms_ombud, source = registry.lasombud, registry.moms_ombud, "registry"
  else:
    note = f" (ombudsregister otillgängligt: {registry.reason})"
    lasombud = _cannot_grant(await _probe_lasombud(session, org_number, actor))
    moms_ombud = _cannot_grant(await _probe_moms_ombud(session, org_number, actor))
    lasombud, moms_ombud = replace(lasombud, detail=f"{lasombud.detail}{note}"), replace(moms_ombud, detail=f"{moms_ombud.detail}{note}")
    source = "service"
  log.info("grant probe completed", {"companyId": company_id, "source": source, "lasombud": lasombud.status, "momsOmbud": moms_ombud.status})
  errors = [probe.detail or "" for probe in (lasombud, moms_ombud) if probe.status == "error"]
  connection = await record_probe_result(
    session,
    company_id=company_id,
    environment=current_skv_environment(),
    org_number=org_number,
    created_by=created_by,
    lasombud=lasombud,
    moms_ombud=moms_ombud,
    error="; ".join(errors) if errors else None,
  )
  return GrantProbeResult(connection, lasombud, moms_ombud, source)


GRANT_ACTIVE_REFUSAL = "SKV_403_GRANT_ACTIVE"
"""last_error of a connection whose reads Skatteverket refuses while the ombudsregister lists the grant."""


def grant_refusal_is_new(last_error: str | None) -> bool:
  """Whether a refusal on a grant the register still lists is news: the row does not carry it yet. Every later hourly run
  finds it there and reports nothing."""
  return last_error != GRANT_ACTIVE_REFUSAL


async def record_grant_refusal(session: AsyncSession, company_id: str, behorighet: SkvBehorighet) -> Literal["withdrawn", "active", "unverified"]:
  """A background read on system credentials was refused (OMBUD_GRANT_MISSING): the API client names every unexplained
  system-mode 403 so, which proves nothing by itself, and the ombudsregister decides. Withdrawn there: denied, and the next
  run uses the user token if there is one. Still listed: the grant stays, reported once per state. Register or proof
  unreadable: nothing changes. Never writes 'revoked' (the user's own disconnect), and never grants anything."""
  environment = current_skv_environment()
  connection = await get_connection(session, company_id, environment)
  if connection is None:
    return "unverified"
  try:
    async with session.begin_nested():
      claim = await _grant_claim(session, company_id, connection.org_number, today_iso_stockholm(connection.created_at))
  except Exception as err:
    # Without the proof a proven grant would read as withdrawn: change nothing.
    log.warn("ownership proof unreadable; grant refusal left for the next run", {"companyId": company_id, "error": str(err)})
    return "unverified"
  registry = await probe_via_ombudsregister(session, connection.org_number, claim, SkvAuditActor(company_id, None))
  if isinstance(registry, RegistryUnavailable):
    return "unverified"
  probe = registry.lasombud if behorighet == "lasombud" else registry.moms_ombud
  if probe.status == "denied":
    await record_probe_result(
      session,
      company_id=company_id,
      environment=environment,
      org_number=connection.org_number,
      lasombud=probe if behorighet == "lasombud" else None,
      moms_ombud=probe if behorighet == "moms_ombud" else None,
      error="OMBUD_GRANT_MISSING",
    )
    return "withdrawn"
  if probe.status != "granted":
    return "unverified"
  if grant_refusal_is_new(connection.last_error):
    log.warn("Skatteverket refused a system read on a grant the ombudsregister lists", {"companyId": company_id, "behorighet": behorighet})
    await record_probe_result(session, company_id=company_id, environment=environment, org_number=connection.org_number, error=GRANT_ACTIVE_REFUSAL)
  return "active"
