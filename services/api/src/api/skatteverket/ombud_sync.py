"""The hourly ombudsregister sync (src/app/api/extensions/skatteverket/ombud/sync/cron/route.ts), ten minutes before the
skattekonto sync, which picks a grant recorded here up on its next run.

Companies appoint the platform as ombud in Skatteverket's e-service and nothing calls back. One register call lists every
huvudman that granted it anything, reconciled against each company's OWN connection row:

- Only rows that already exist are touched: a member's appoint button made it, the tenant's explicit opt-in.
- A row whose company may not hold the connection on its org number (ombud_claim_standing) is never granted, and a grant it
  holds is withdrawn.
- A row 'revoked' by the tenant's own "Koppla från" stays revoked until a member verifies again.
- A listed huvudman is granted or denied per behörighet, where a role signed before the opt-in counts only with a BankID
  proof (grant_counts_for). An unlisted one is denied both, subject to the guards.

It runs in shadow mode too: it only records grant state, never which credentials a read uses.

Downgrade guards: an empty register while rows exist downgrades nothing, and a run that would fully deny more than half of
the granted rows (and at least three) applies no downgrade at all: a renamed role code or a partial answer must not push
every company back onto its personal tokens."""

import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.cron_context import CronContext
from api.common.dates import today_iso_stockholm
from api.skatteverket.connection_store import (
  GrantProbe,
  GrantStatus,
  OmbudClaim,
  SkvBehorighet,
  SkvCompanyConnection,
  find_companies_with_ownership_proof,
  get_ombud_claim_standings,
  list_connections,
  record_probe_result,
)
from api.skatteverket.enabled import is_skatteverket_enabled
from api.skatteverket.ombud_client import (
  OMBUD_ROLE_KEYS,
  HuvudmanGrantSummary,
  OmbudGrantClaim,
  grant_counts_for,
  grant_predates_opt_in,
  list_ombud_grants,
  summarize_grants,
)
from api.skatteverket.resolve_auth import current_skv_environment
from api.skatteverket.system_auth.config import get_system_auth_mode, is_system_auth_configured

TIME_BUDGET_S = 50
MASS_DOWNGRADE_MIN_ROWS = 3
MASS_DOWNGRADE_MAX_SHARE = 0.5


class OmbudRegisterLookupError(Exception):
  """The register could not be read (the route's 502): the run fails with no row touched."""


@dataclass(frozen=True, slots=True)
class Decision:
  """What the register says about one opted-in row. 'contested': the company is not the one claimant of its org number proven
  with BankID; it is not granted, and a grant it holds is withdrawn (the probes are present exactly then).
  'unrecognized': the register lists roles we cannot name, never a denial. 'record' updates from the register; 'downgrade'
  is a granted row that would lose every grant."""

  kind: Literal["unchanged", "contested", "unrecognized", "record", "downgrade"]
  row: SkvCompanyConnection
  lasombud: GrantProbe | None = None
  moms_ombud: GrantProbe | None = None


def _is_any_granted(row: SkvCompanyConnection) -> bool:
  return "granted" in (row.lasombud_status, row.moms_ombud_status)


def _predates_without_proof(row: SkvCompanyConnection, summary: HuvudmanGrantSummary | None) -> list[SkvBehorighet]:
  """The behörigheter active at Skatteverket that would not count for the row without BankID proof."""
  claim = OmbudGrantClaim(today_iso_stockholm(row.created_at), {"lasombud": None, "moms_ombud": None})
  return [key for key in OMBUD_ROLE_KEYS if grant_predates_opt_in(summary, key, claim)]


def plan_decisions(
  rows: Sequence[SkvCompanyConnection],
  grants: Mapping[str, HuvudmanGrantSummary],
  today: str,
  held_back: Collection[str] = (),
  proofs: Mapping[SkvBehorighet, Mapping[str, str]] | None = None,
) -> list[Decision]:
  """What to do with each row, without writing: the guards need the whole picture first. `held_back`: company ids whose claim
  on their org number is not clear. `proofs`: per behörighet and company id the latest day it was proven with BankID."""
  proven = proofs or {"lasombud": {}, "moms_ombud": {}}
  decisions: list[Decision] = []
  for row in rows:
    if row.company_id in held_back:
      # Frozen in both directions, outside the downgrade guards on purpose: this is the guard.
      if _is_any_granted(row):
        denied = GrantProbe(
          "denied",
          f"ombudsregister {today}: organisationsnumret används av fler än ett företag och är inte bekräftat med BankID i bara det här",
        )
        decisions.append(Decision("contested", row, denied, denied))
      else:
        decisions.append(Decision("contested", row))
      continue
    summary = grants.get(row.org_number)
    if summary and summary.roles and not summary.recognized:
      decisions.append(Decision("unrecognized", row))
      continue
    claim = OmbudGrantClaim(today_iso_stockholm(row.created_at), {key: proven[key].get(row.company_id) for key in OMBUD_ROLE_KEYS})
    statuses: dict[SkvBehorighet, GrantStatus] = {key: "granted" if grant_counts_for(summary, key, claim) else "denied" for key in OMBUD_ROLE_KEYS}
    predates = [key for key in OMBUD_ROLE_KEYS if grant_predates_opt_in(summary, key, claim)]
    if summary:
      detail = f"ombudsregister {today}: roller {', '.join(summary.roles) or 'inga'}"
      if predates:
        detail += f"; signerad före kopplingen {claim.opt_in_day}, inget BankID-bevis sedan dess"
    else:
      detail = f"ombudsregister {today}: huvudman saknas"
    # A row already showing exactly this state is left alone: a never-listed company is written once, then skipped.
    if row.lasombud_status == statuses["lasombud"] and row.moms_ombud_status == statuses["moms_ombud"]:
      decisions.append(Decision("unchanged", row))
      continue
    probes = {key: GrantProbe(statuses[key], detail, "predates_opt_in" if key in predates else None) for key in OMBUD_ROLE_KEYS}
    loses_everything = _is_any_granted(row) and "granted" not in statuses.values()
    decisions.append(Decision("downgrade" if loses_everything else "record", row, probes["lasombud"], probes["moms_ombud"]))
  return decisions


async def run_ombud_sync(session: AsyncSession, ctx: CronContext) -> dict[str, Any]:
  if not is_skatteverket_enabled():
    return {"message": "Skatteverket extension disabled", "processed": 0}
  if get_system_auth_mode() == "off" or not is_system_auth_configured():
    return {"message": "System auth not active", "processed": 0}

  started = time.monotonic()
  environment = current_skv_environment()
  today = today_iso_stockholm()
  try:
    # The whole register: the platform's own call as ombud, with no company to audit it against.
    grants = summarize_grants(await list_ombud_grants(session, "ombud_register", empty_on_404=True), today)
  except Exception as err:
    ctx.log.error("ombudsregister lookup failed", message=str(err))  # noqa: TRY400 - the TS log.error
    raise OmbudRegisterLookupError("Ombudsregister lookup failed") from err

  rows = [row for row in await list_connections(session, environment) if row.status != "revoked"]
  standings = await get_ombud_claim_standings(session, [OmbudClaim(row.company_id, row.org_number) for row in rows])
  held_back = {company_id for company_id, standing in standings.items() if standing != "clear"}
  # Proof is read only for the rows it can change: a grant signed before the opt-in. A failed read raises, so a run never
  # mistakes it for "no proof" and denies a proven grant.
  proofs: dict[SkvBehorighet, dict[str, str]] = {}
  for key in OMBUD_ROLE_KEYS:
    claims = [
      OmbudClaim(row.company_id, row.org_number)
      for row in rows
      if row.company_id not in held_back and key in _predates_without_proof(row, grants.get(row.org_number))
    ]
    proofs[key] = await find_companies_with_ownership_proof(session, claims, key)
  decisions = plan_decisions(rows, grants, today, held_back, proofs)

  granted_now = sum(1 for row in rows if _is_any_granted(row))
  full_downgrades = sum(1 for decision in decisions if decision.kind == "downgrade")
  empty_register = not grants and bool(rows)
  mass_downgrade = full_downgrades >= MASS_DOWNGRADE_MIN_ROWS and full_downgrades > granted_now * MASS_DOWNGRADE_MAX_SHARE
  guard_tripped = empty_register or mass_downgrade
  if guard_tripped:
    ctx.log.warning(
      "downgrade guard tripped; no row is downgraded this run",
      environment=environment,
      registryHuvudman=len(grants),
      rows=len(rows),
      grantedNow=granted_now,
      plannedDowngrades=full_downgrades,
      reason="empty_register" if empty_register else "mass_downgrade",
    )

  counts = dict.fromkeys(("granted", "denied", "revoked", "unchanged", "contested", "unrecognized", "failed", "skipped"), 0)
  for decision in decisions:
    if time.monotonic() - started > TIME_BUDGET_S or (decision.kind == "downgrade" and guard_tripped):
      counts["skipped"] += 1
      continue
    if decision.kind in ("contested", "unrecognized", "unchanged"):
      counts[decision.kind] += 1
    if decision.lasombud is None or decision.moms_ombud is None:
      continue
    recorded = await record_probe_result(
      session,
      company_id=decision.row.company_id,
      environment=environment,
      org_number=decision.row.org_number,
      lasombud=decision.lasombud,
      moms_ombud=decision.moms_ombud,
    )
    if recorded is None:
      counts["failed"] += 1
    elif decision.kind in ("downgrade", "contested"):
      counts["revoked"] += 1
    elif "granted" in (decision.lasombud.status, decision.moms_ombud.status):
      counts["granted"] += 1
    else:
      counts["denied"] += 1

  return {
    "environment": environment,
    "registryHuvudman": len(grants),
    "rows": len(rows),
    **counts,
    "guardTripped": guard_tripped,
    "guardReason": "empty_register" if empty_register else "mass_downgrade" if mass_downgrade else None,
    "durationMs": round((time.monotonic() - started) * 1000),
  }
