"""The entitlement gate (port of src/lib/entitlements/has-capability.ts and of the company_capability_grant_rows RPC).

The single primitive behind the paywall ("non-payer loses functionality") and the modularity-out ("hide a module
this company doesn't need"): does this company hold the capability, fail-closed, resolved server-side? Two
orthogonal axes, AND-ed together:

  ENTITLEMENT: an unexpired capability_grant on the company OR its firm/team.
  ENABLEMENT : not explicitly disabled in company_capability_config (absent == enabled).

The company is resolved by the CALLER (the request context, the validated API key): never taken from untrusted input
here.

Self-hosted deployments are all-on for everything the instance runs itself. The exception is the
CONNECTOR_CAPABILITIES (bank sync, Skatteverket, org lookup, migration, Peppol): those run on services the hosted
operator runs, so on a self-host they fall through to the grant lookup, reading only `source = 'connector'` grants
(the trial-seed trigger writes trial rows on every company insert, self-hosts included), unless the instance serves
the upstream from its own credentials (api.companies.own_credentials).

Local development is all-on (FORTKNOX_ENV=development, Accounted's NODE_ENV=development; not testing, so the suite
exercises the real gate), and FORTKNOX_DISABLE_PAYWALL=true is the escape hatch for a local production build.
FORTKNOX_FORCE_PAYWALL=true wins over both and runs the real gate.

Accounted's PostgREST plumbing has no counterpart: the URL-length chunking of the bulk reads is one ANY() query per
table, and the direct-read fallback when the RPC was missing (PGRST202) is gone with PostgREST.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, TypedDict
from uuid import UUID

from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.uuid import is_uuid
from api.common.public_flags import flag_enabled, is_self_hosted
from api.companies.entitlement_keys import CAPABILITY, PAID_CAPABILITIES, CapabilityKey, is_connector_capability
from api.companies.entitlements import MultiUserAccess, compute_multi_user_state
from api.companies.own_credentials import has_own_credentials_for
from api.settings import Environment, settings

# ── Bypasses ─────────────────────────────────────────────────────────────────────────────────────────────────


def _is_dev_bypass() -> bool:
  """Development is all-on; FORCE_PAYWALL can only make gating stricter, so it wins."""
  if flag_enabled(settings.FORCE_PAYWALL):
    return False
  return settings.ENV == Environment.development or flag_enabled(settings.DISABLE_PAYWALL)


def _is_bypassed_for(key: str) -> bool:
  """Whether the gate is bypassed for ONE capability: a self-host holds every local capability (FORCE_PAYWALL
  included) and every connector capability it serves from its own credentials; the rest behave like hosted."""
  if is_self_hosted() and (not is_connector_capability(key) or has_own_credentials_for(key)):
    return True
  return _is_dev_bypass()


def _connector_grants_only() -> bool:
  """Whether only the connector sync's own grants may unlock a capability (a self-host has no trial)."""
  return is_self_hosted()


def _is_paywall_bypassed() -> bool:
  """Whether the gate is bypassed for EVERY capability at once (the bulk entitlement shape)."""
  return _is_dev_bypass()


def _grant_is_active(expires_at: datetime | None, now: datetime) -> bool:
  return expires_at is None or expires_at > now


# ── company_capability_grant_rows (the SECURITY DEFINER RPC) ─────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class CapabilityGrantRow:
  capability_key: str
  expires_at: datetime | None
  source: str
  team_id: UUID | None


class CapabilityGrantRowsRefused(Exception):
  """The RPC's tenant guard: a signed-in caller asked about a company they are not a member of (sqlstate 42501)."""

  sqlstate = "42501"

  def __init__(self, company_id: UUID | str) -> None:
    super().__init__(f"unauthorized: caller is not a member of company {company_id}")


async def company_capability_grant_rows(
  session: AsyncSession, company_id: UUID, capability_keys: list[str], connector_only: bool = False
) -> list[CapabilityGrantRow]:
  """`company_capability_grant_rows(p_company_id, p_capability_keys, p_connector_only)`: the company's own and its
  byrå team's grant rows for the keys (expired ones included; only source 'connector' when connector_only). A
  company member who is not on the team still sees the team's rows. A signed-in non-member is refused with 42501;
  with no user (a trusted server path) the guard passes, as the service role did."""
  allowed = (
    await session.execute(text("SELECT app.current_user_id() IS NULL OR public.caller_is_company_member(CAST(:c AS uuid))"), {"c": str(company_id)})
  ).scalar_one()
  if not allowed:
    raise CapabilityGrantRowsRefused(company_id)
  rows = (
    await session.execute(
      text("""
        SELECT g.capability_key::text AS capability_key, g.expires_at, g.source::text AS source, g.team_id
        FROM capability_grants g
        WHERE (
                g.company_id = CAST(:c AS uuid)
                OR g.team_id = (SELECT c.team_id FROM companies c WHERE c.id = CAST(:c AS uuid))
              )
          AND g.capability_key = ANY(CAST(:keys AS text[]))
          AND (NOT :connector_only OR g.source = 'connector')
      """),
      {"c": str(company_id), "keys": list(capability_keys), "connector_only": connector_only},
    )
  ).all()
  return [CapabilityGrantRow(r.capability_key, r.expires_at, r.source, r.team_id) for r in rows]


async def _read_grants(session: AsyncSession, company_id: UUID, keys: list[str]) -> list[CapabilityGrantRow] | None:
  """Every grant row that applies to the company, narrowed to `keys` (and to connector rows on a self-host); None on
  any read error, the refusal included, in a savepoint so the caller's transaction carries on."""
  try:
    async with session.begin_nested():
      return await company_capability_grant_rows(session, company_id, keys, _connector_grants_only())
  except (SQLAlchemyError, CapabilityGrantRowsRefused):
    return None


# ── Bulk resolution ──────────────────────────────────────────────────────────────────────────────────────────


class CapabilityResolutionError(Exception):
  """A bulk resolution read failed: background jobs report a failed run instead of treating every payer as
  ineligible."""


async def _bulk_grant_scopes(session: AsyncSession, column: Literal["company_id", "team_id"], ids: list[str], key: str, connector_only: bool) -> list[Any]:
  """The (company_id, team_id, expires_at) grant rows of the key whose `column` is one of `ids`."""
  return list(
    (
      await session.execute(
        text(f"""
          SELECT company_id::text AS company_id, team_id::text AS team_id, expires_at FROM capability_grants
          WHERE capability_key = :k AND {column} = ANY(CAST(:ids AS uuid[]))
            {"AND source = 'connector'" if connector_only else ""}
        """),
        {"k": key, "ids": ids},
      )
    ).all()
  )


async def get_company_ids_with_capability(session: AsyncSession, company_ids: list[str], key: str) -> set[str]:
  """Resolve a cron or batch work list before applying its processing limit: the bulk counterpart to has_capability
  (company and firm grants cascade, expired grants do not, an explicit company-level disable wins). Any read failure
  raises CapabilityResolutionError."""
  valid_company_ids = list(dict.fromkeys(i for i in company_ids if is_uuid(i)))
  if not valid_company_ids:
    return set()
  if _is_bypassed_for(key):
    return set(valid_company_ids)

  try:
    companies = (
      await session.execute(
        text("SELECT id::text AS id, team_id::text AS team_id FROM companies WHERE id = ANY(CAST(:ids AS uuid[]))"), {"ids": valid_company_ids}
      )
    ).all()
  except SQLAlchemyError as e:
    raise CapabilityResolutionError(f"Failed to resolve capability company scopes: {e}") from e
  try:
    disabled = (
      await session.execute(
        text("""
          SELECT company_id::text FROM company_capability_config
          WHERE capability_key = :k AND enabled = false AND company_id = ANY(CAST(:ids AS uuid[]))
        """),
        {"k": key, "ids": valid_company_ids},
      )
    ).scalars()
    disabled_company_ids = set(disabled)
  except SQLAlchemyError as e:
    raise CapabilityResolutionError(f"Failed to resolve capability config: {e}") from e

  team_ids = list(dict.fromkeys(c.team_id for c in companies if c.team_id))
  only_connector_grants = _connector_grants_only()
  try:
    grants = await _bulk_grant_scopes(session, "company_id", valid_company_ids, key, only_connector_grants)
  except SQLAlchemyError as e:
    raise CapabilityResolutionError(f"Failed to resolve company capability grants: {e}") from e
  if team_ids:
    try:
      grants += await _bulk_grant_scopes(session, "team_id", team_ids, key, only_connector_grants)
    except SQLAlchemyError as e:
      raise CapabilityResolutionError(f"Failed to resolve firm capability grants: {e}") from e

  now = datetime.now(UTC)
  active_company_grants: set[str] = set()
  active_team_grants: set[str] = set()
  for grant in grants:
    if not _grant_is_active(grant.expires_at, now):
      continue
    if grant.company_id:
      active_company_grants.add(grant.company_id)
    if grant.team_id:
      active_team_grants.add(grant.team_id)

  return {
    c.id
    for c in companies
    if c.id not in disabled_company_ids and (c.id in active_company_grants or (c.team_id is not None and c.team_id in active_team_grants))
  }


# ── The single-company gate ──────────────────────────────────────────────────────────────────────────────────


async def has_capability(session: AsyncSession, company_id: UUID | str, capability: str) -> bool:
  """Whether the company currently holds the capability (entitled AND enabled). Fail-closed on a grants read error."""
  if _is_bypassed_for(capability):
    return True
  if not is_uuid(str(company_id)):
    return False  # fail-closed: never query a non-UUID

  # ENTITLEMENT axis: any unexpired grant on the company or its team.
  grants = await _read_grants(session, UUID(str(company_id)), [capability])
  if grants is None:
    return False
  now = datetime.now(UTC)
  if not any(_grant_is_active(g.expires_at, now) for g in grants):
    return False

  # ENABLEMENT axis: explicitly turned off for this company? (absence == enabled; a read error reads as absent)
  try:
    async with session.begin_nested():
      enabled = (
        await session.execute(
          text("SELECT enabled FROM company_capability_config WHERE company_id = CAST(:c AS uuid) AND capability_key = :k"),
          {"c": str(company_id), "k": capability},
        )
      ).scalar_one_or_none()
  except SQLAlchemyError:
    enabled = None
  return enabled is not False


# ── The blocked envelope ─────────────────────────────────────────────────────────────────────────────────────

# Bilingual paywall copy, shared by every transport (HTTP route, MCP tool, commit executor).
CAPABILITY_BLOCKED_MESSAGE_SV = "Den här funktionen kräver en betald prenumeration. Uppgradera för att fortsätta använda externa tjänster."
CAPABILITY_BLOCKED_MESSAGE_EN = "This feature requires a paid subscription. Upgrade to keep using external services."

# Self-host variant: the remedy there is a connector key (or the instance's own upstream credentials), never a hosted
# subscription. Accounted named itself and GNUBOK_CONNECTOR_KEY; Fortknox names itself and its env prefix.
CAPABILITY_BLOCKED_MESSAGE_SELF_HOSTED_SV = (
  "Den här funktionen kräver en connector-nyckel från Fortknox (FORTKNOX_CONNECTOR_KEY) eller instansens egna API-uppgifter för tjänsten."
)
CAPABILITY_BLOCKED_MESSAGE_SELF_HOSTED_EN = (
  "This feature requires a Fortknox connector key (FORTKNOX_CONNECTOR_KEY) or the instance's own API credentials for the service."
)


def _blocked_message_sv() -> str:
  return CAPABILITY_BLOCKED_MESSAGE_SELF_HOSTED_SV if is_self_hosted() else CAPABILITY_BLOCKED_MESSAGE_SV


def _blocked_message_en() -> str:
  return CAPABILITY_BLOCKED_MESSAGE_SELF_HOSTED_EN if is_self_hosted() else CAPABILITY_BLOCKED_MESSAGE_EN


def capability_blocked_response(key: str) -> JSONResponse:
  """The standard bilingual 403 for a capability-blocked endpoint (the sandbox guard's envelope)."""
  return JSONResponse(
    {"error": _blocked_message_sv(), "error_en": _blocked_message_en(), "capability_blocked": True, "capability": key},
    status_code=403,
  )


class CapabilityBlockedError(TypedDict):
  code: Literal["capability_blocked"]
  capability_blocked: Literal[True]
  capability: str
  message_sv: str
  message_en: str


def capability_blocked_error(key: str) -> CapabilityBlockedError:
  """Transport-free counterpart to capability_blocked_response (the MCP dispatcher, the pending-operation commit
  executor): same copy and the same capability_blocked marker."""
  return {
    "code": "capability_blocked",
    "capability_blocked": True,
    "capability": key,
    "message_sv": _blocked_message_sv(),
    "message_en": _blocked_message_en(),
  }


async def require_capability(session: AsyncSession, company_id: UUID | str, key: str) -> JSONResponse | None:
  """Check and answer in one call: the 403 to return from the route, or None when the route should proceed."""
  if await has_capability(session, company_id, key):
    return None
  return capability_blocked_response(key)


# ── Bulk entitlements for the client company context ─────────────────────────────────────────────────────────

type EntitlementState = Literal["trial", "trial_expired", "lapsed_subscription", "paid", "none"]

# company_subscriptions.status values that count as a live subscription.
PAYING_SUBSCRIPTION_STATUSES = ("active", "trialing", "past_due")


def _iso(value: datetime | None) -> str | None:
  return value.isoformat() if value is not None else None


@dataclass(frozen=True, slots=True)
class EntitlementCoverage:
  """HOW a paid company is covered: 'subscription' (a live Stripe subscription), 'team' (an active team-scoped grant,
  the byrå agreement) or 'agreement' (an active company-scoped manual/comp grant; covered_until is the earliest dated
  expiry among those, None when all are open-ended). multi_user grants never count."""

  kind: Literal["subscription", "team", "agreement"]
  covered_until: datetime | None = None


@dataclass(frozen=True, slots=True)
class CompanyEntitlements:
  capabilities: list[CapabilityKey]
  # The trial's expiry while the trial is the SOLE source of paid access.
  trial_ends_at: datetime | None
  entitlement_state: EntitlementState
  # When the lapsed trial ran out (latest trial expires_at), only while 'trial_expired'.
  trial_expired_at: datetime | None
  multi_user: MultiUserAccess
  # None unless the company is covered by something other than the trial.
  coverage: EntitlementCoverage | None

  def to_wire(self) -> dict[str, Any]:
    """The CompanyEntitlements shape the web company context reads (camelCase, ISO timestamps)."""
    return {
      "capabilities": list(self.capabilities),
      "trialEndsAt": _iso(self.trial_ends_at),
      "entitlementState": self.entitlement_state,
      "trialExpiredAt": _iso(self.trial_expired_at),
      "multiUser": {"state": self.multi_user.state, "graceEndsAt": self.multi_user.grace_ends_at},
      "coverage": {"kind": self.coverage.kind, "coveredUntil": _iso(self.coverage.covered_until)} if self.coverage is not None else None,
    }


async def _optional(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[Any]:
  """A read whose error reads as no rows (PostgREST's `data: null`), in a savepoint."""
  try:
    async with session.begin_nested():
      return list((await session.execute(text(sql), params)).all())
  except SQLAlchemyError:
    return []


async def get_company_entitlements(session: AsyncSession, company_id: UUID | str) -> CompanyEntitlements:
  """Which PAID capabilities a company holds (entitled AND enabled) plus its trial state, to seed the client company
  context. Accounted's `teamId` option only fed the PGRST202 direct-read fallback and has no counterpart."""
  if _is_paywall_bypassed():
    return CompanyEntitlements(list(PAID_CAPABILITIES), None, "paid", None, MultiUserAccess("entitled"), None)
  if not is_uuid(str(company_id)):
    return CompanyEntitlements([], None, "none", None, MultiUserAccess("frozen"), None)

  # Self-hosted: every local capability (and every own-credentials connector key) is held outright; only the
  # remaining connector keys among the paid ones are read from grants.
  self_hosted = is_self_hosted()

  def self_host_local(k: str) -> bool:
    return not is_connector_capability(k) or has_own_credentials_for(k)

  local_paid = [k for k in PAID_CAPABILITIES if self_host_local(k)] if self_hosted else []
  queried_keys = [k for k in PAID_CAPABILITIES if not self_host_local(k)] if self_hosted else list(PAID_CAPABILITIES)

  cid = str(company_id)
  configs = await _optional(session, "SELECT capability_key FROM company_capability_config WHERE company_id = CAST(:c AS uuid) AND enabled = false", {"c": cid})
  subscription = await _optional(session, "SELECT status FROM company_subscriptions WHERE company_id = CAST(:c AS uuid)", {"c": cid})
  # A self-host serving every connector upstream from its own credentials has nothing to read from grants.
  grants = (await _read_grants(session, UUID(cid), queried_keys) or []) if queried_keys else []

  now = datetime.now(UTC)
  entitled: set[str] = set(local_paid)
  # Latest trial expiry across ALL trial rows, expired ones included: this is what tells the UI the trial ENDED.
  latest_trial_expiry: datetime | None = None
  has_active_non_trial_grant = False
  has_active_connector_grant = False
  has_active_stripe_grant = False
  has_active_team_grant = False
  has_active_agreement_grant = False
  agreement_covered_until: datetime | None = None
  multi_user_rows: list[datetime | None] = []
  for row in grants:
    # Self-host: a trial-seeded (or any non-connector) row never unlocks a connector capability.
    if self_hosted and row.source != "connector":
      continue
    if row.capability_key == CAPABILITY.multi_user:
      multi_user_rows.append(row.expires_at)
    if row.source == "trial" and row.expires_at is not None and (latest_trial_expiry is None or row.expires_at > latest_trial_expiry):
      latest_trial_expiry = row.expires_at
    if not _grant_is_active(row.expires_at, now):
      continue
    entitled.add(row.capability_key)
    if row.source == "connector":
      has_active_connector_grant = True
    # A multi_user grant alone is a seat, not the paid product.
    if row.source == "trial" or row.capability_key == CAPABILITY.multi_user:
      continue
    has_active_non_trial_grant = True
    if row.source == "stripe":
      has_active_stripe_grant = True
    elif row.team_id:
      has_active_team_grant = True
    else:
      has_active_agreement_grant = True
      if row.expires_at is not None and (agreement_covered_until is None or row.expires_at < agreement_covered_until):
        agreement_covered_until = row.expires_at

  if self_hosted:
    # No trial on a self-host: 'paid' while a connector grant is active, 'none' otherwise. Disables still apply.
    for c in configs:
      entitled.discard(c.capability_key)
    return CompanyEntitlements(
      [k for k in PAID_CAPABILITIES if k in entitled],
      None,
      "paid" if has_active_connector_grant else "none",
      None,
      # multi_user is a local capability: a self-host is never seat-gated.
      MultiUserAccess("entitled"),
      None,
    )

  # Paying/comped companies are not "on trial" even if the seeded trial rows haven't expired yet.
  trial_is_active = latest_trial_expiry is not None and latest_trial_expiry > now
  trial_ends_at = latest_trial_expiry if not has_active_non_trial_grant and trial_is_active else None

  subscription_status: str | None = subscription[0].status if subscription else None
  trial_expired_at: datetime | None = None
  entitlement_state: EntitlementState
  if has_active_non_trial_grant:
    entitlement_state = "paid"
  elif trial_ends_at is not None:
    entitlement_state = "trial"
  elif subscription_status and subscription_status not in PAYING_SUBSCRIPTION_STATUSES:
    entitlement_state = "lapsed_subscription"
  elif latest_trial_expiry is not None:
    entitlement_state = "trial_expired"
    trial_expired_at = latest_trial_expiry
  else:
    entitlement_state = "none"

  multi_user = compute_multi_user_state(multi_user_rows, now)

  # Subscription first: a Stripe customer who also holds a manual grant still manages their plan in the portal. A
  # live subscription status counts even before its stripe grants land (deferred first charge: 'trialing').
  coverage: EntitlementCoverage | None = None
  if has_active_stripe_grant or (subscription_status is not None and subscription_status in PAYING_SUBSCRIPTION_STATUSES):
    coverage = EntitlementCoverage("subscription")
  elif has_active_team_grant:
    coverage = EntitlementCoverage("team")
  elif has_active_agreement_grant:
    coverage = EntitlementCoverage("agreement", agreement_covered_until)

  if not entitled:
    return CompanyEntitlements([], None, entitlement_state, trial_expired_at, multi_user, coverage)

  # Subtract any explicitly-disabled (enablement axis).
  for c in configs:
    entitled.discard(c.capability_key)

  return CompanyEntitlements([k for k in PAID_CAPABILITIES if k in entitled], trial_ends_at, entitlement_state, trial_expired_at, multi_user, coverage)
