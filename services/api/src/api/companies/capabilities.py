"""The entitlement gate (port of src/lib/entitlements/has-capability.ts and of the company_capability_grant_rows RPC).

The single primitive behind the paywall ("non-payer loses functionality") and the modularity-out ("hide a module
this company doesn't need"): does this company hold the capability, fail-closed, resolved server-side? Two
orthogonal axes, AND-ed together:

  ENTITLEMENT: an unexpired capability_grant on the company OR its firm/team.
  ENABLEMENT : not explicitly disabled in company_capability_config (absent == enabled).

The company is resolved by the CALLER (the request context, the validated API key): never taken from untrusted input
here.

Self-hosted deployments are all-on for everything the instance runs itself. The exception is the
CONNECTOR_CAPABILITIES (bank sync, Skatteverket, org lookup, migration, Peppol, collections): those run on services the hosted
operator runs, so on a self-host they fall through to the grant lookup, reading only `source = 'connector'` grants
(the trial-seed trigger writes trial rows on every company insert, self-hosts included), unless the instance serves
the upstream from its own credentials (api.companies.own_credentials).

Local development is all-on (FORTKNOX_ENV=development, Accounted's NODE_ENV=development; not testing, so the suite
exercises the real gate), and FORTKNOX_DISABLE_PAYWALL=true is the escape hatch for a local production build.
FORTKNOX_FORCE_PAYWALL=true wins over both and runs the real gate.

FORTKNOX_EVERYTHING_FREE (the default, docs/port/RULINGS.md 17) answers the ENTITLEMENT axis with yes on a hosted
instance; the ENABLEMENT axis still applies, which the bypasses skip.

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
from api.common.logger import create_logger
from api.common.public_flags import flag_enabled, is_self_hosted
from api.companies.entitlement_keys import CAPABILITY, PAID_CAPABILITIES, CapabilityKey, is_connector_capability
from api.companies.entitlements import MultiUserAccess, compute_multi_user_state
from api.companies.grant_coverage import grant_coverage, is_live_grant
from api.companies.own_credentials import has_own_credentials_for
from api.settings import Environment, settings

log = create_logger("entitlements")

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


def is_everything_free() -> bool:
  """Whether every company is entitled to every capability without a grant. Not on a self-host, whose connector
  capabilities run on the hosted operator's services."""
  return settings.EVERYTHING_FREE and not flag_enabled(settings.FORCE_PAYWALL) and not is_self_hosted()


def _grant_is_active(expires_at: datetime | None, now: datetime) -> bool:
  return expires_at is None or expires_at > now


def _grant_counts(source: str | None, exclude_trial: bool) -> bool:
  """Which grants count. `exclude_trial` leaves out the 30-day trial every company is seeded with (source =
  'trial'), so only a paid grant answers: Stripe (including a card entered during the trial, which Stripe keeps
  'trialing'), or a manual, comp or team agreement. For services that cost per company, such as an Open Payments bank
  consent."""
  return not (exclude_trial and source == "trial")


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


async def _read_grants_or_raise(session: AsyncSession, company_id: UUID, keys: list[str]) -> list[CapabilityGrantRow]:
  """Every grant row that applies to the company, narrowed to `keys` (and to connector rows on a self-host), in a
  savepoint so the caller's transaction carries on after a failed read."""
  async with session.begin_nested():
    return await company_capability_grant_rows(session, company_id, keys, _connector_grants_only())


async def _read_grants(session: AsyncSession, company_id: UUID, keys: list[str]) -> list[CapabilityGrantRow] | None:
  """_read_grants_or_raise, None on any read error, the refusal included."""
  try:
    return await _read_grants_or_raise(session, company_id, keys)
  except (SQLAlchemyError, CapabilityGrantRowsRefused):
    return None


def _sqlstate(error: Exception) -> str | None:
  return getattr(error, "sqlstate", None) or getattr(getattr(error, "orig", None), "sqlstate", None)


# ── Bulk resolution ──────────────────────────────────────────────────────────────────────────────────────────


class CapabilityResolutionError(Exception):
  """A bulk resolution read failed: background jobs report a failed run instead of treating every payer as
  ineligible."""


async def _bulk_grant_scopes(session: AsyncSession, column: Literal["company_id", "team_id"], ids: list[str], key: str, connector_only: bool) -> list[Any]:
  """The (company_id, team_id, expires_at, source) grant rows of the key whose `column` is one of `ids`."""
  return list(
    (
      await session.execute(
        text(f"""
          SELECT company_id::text AS company_id, team_id::text AS team_id, expires_at, source::text AS source
          FROM capability_grants
          WHERE capability_key = :k AND {column} = ANY(CAST(:ids AS uuid[]))
            {"AND source = 'connector'" if connector_only else ""}
        """),
        {"k": key, "ids": ids},
      )
    ).all()
  )


async def get_company_ids_with_capability(session: AsyncSession, company_ids: list[str], key: str, *, exclude_trial: bool = False) -> set[str]:
  """Resolve a cron or batch work list before applying its processing limit: the bulk counterpart to has_capability
  (company and firm grants cascade, expired grants do not, an explicit company-level disable wins). Any read failure
  raises CapabilityResolutionError.

  A deleted company (archived_at set) is entitled to nothing, bypass included: the bank-sync, Open Payments and
  skattekonto crons take this list as their work list, and a trial or a byrå team grant outlives the delete
  (accounted#198). A restored company (archived_at back to null) is entitled again with no other step."""
  valid_company_ids = list(dict.fromkeys(i for i in company_ids if is_uuid(i)))
  if not valid_company_ids:
    return set()
  bypassed = _is_bypassed_for(key)

  try:
    companies = (
      await session.execute(
        text("SELECT id::text AS id, team_id::text AS team_id FROM companies WHERE id = ANY(CAST(:ids AS uuid[])) AND archived_at IS NULL"),
        {"ids": valid_company_ids},
      )
    ).all()
  except SQLAlchemyError as e:
    raise CapabilityResolutionError(f"Failed to resolve capability company scopes: {e}") from e
  if bypassed:
    return {c.id for c in companies}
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

  if is_everything_free():
    return {c.id for c in companies if c.id not in disabled_company_ids}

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
    if not _grant_counts(grant.source, exclude_trial):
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


async def has_capability(session: AsyncSession, company_id: UUID | str, capability: str, *, exclude_trial: bool = False) -> bool:
  """Whether the company currently holds the capability (entitled AND enabled). Fail-closed on a grants read error."""
  if _is_bypassed_for(capability):
    return True
  if not is_uuid(str(company_id)):
    return False  # fail-closed: never query a non-UUID

  if not is_everything_free() and not await _has_live_grant(session, company_id, capability, exclude_trial):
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


async def _has_live_grant(session: AsyncSession, company_id: UUID | str, capability: str, exclude_trial: bool) -> bool:
  """The ENTITLEMENT axis: any unexpired grant on the company or its team."""
  try:
    grants = await _read_grants_or_raise(session, UUID(str(company_id)), [capability])
  except (SQLAlchemyError, CapabilityGrantRowsRefused) as e:
    # Fail closed, but say so: callers (the webshop/Stripe runner, the AGI and VAT receipt crons) read False as "not
    # entitled" and silently skip the company (accounted#115).
    log.error(  # noqa: TRY400 (the TS's log.error, no traceback)
      "capability grants read failed; failing closed",
      {"companyId": str(company_id), "capability": capability, "code": _sqlstate(e), "reason": str(e)},
    )
    return False
  now = datetime.now(UTC)
  return any(_grant_is_active(g.expires_at, now) and _grant_counts(g.source, exclude_trial) for g in grants)


@dataclass(frozen=True, slots=True)
class CapabilityAxes:
  """The two axes has_capability ANDs together, kept apart: the keys the company is ENTITLED to (an unexpired grant on
  the company or its team, or a bypass, decided exactly as has_capability decides it) and the ones it has DISABLED (a
  company_capability_config row that is not enabled = true). Of the extra `config_keys`, the ones a row turns off
  and the ones a row explicitly turns on (a package switched on wins over a profile that leaves it off), read in the
  same config query and never looked up as grants."""

  entitled: frozenset[str]
  disabled: frozenset[str]
  disabled_config_keys: frozenset[str]
  enabled_config_keys: frozenset[str]


async def read_capability_axes(session: AsyncSession, company_id: UUID | str, keys: list[str], *, config_keys: list[str] | None = None) -> CapabilityAxes:
  """Both axes for several keys in one grant read and one config read, for a caller that has to say WHY a capability
  is unavailable, not only whether it is (the capabilities report). `config_keys` are config keys that are not
  capability keys (the package switches share the table), read on the enablement axis only.

  Unlike the gate, a failed read raises instead of failing closed: a report that says "needs a plan" because a query
  failed would tell the company to pay for something it may already have."""
  if not is_uuid(str(company_id)):
    raise ValueError("read_capability_axes: company_id is not a uuid")
  unique = list(dict.fromkeys(keys))
  config_only = [k for k in dict.fromkeys(config_keys or []) if k not in unique]
  if not unique and not config_only:
    return CapabilityAxes(frozenset(), frozenset(), frozenset(), frozenset())
  free = is_everything_free()
  queried = [k for k in unique if not free and not _is_bypassed_for(k)]

  try:
    grants = await _read_grants_or_raise(session, UUID(str(company_id)), queried) if queried else []
  except (SQLAlchemyError, CapabilityGrantRowsRefused) as e:
    raise CapabilityResolutionError(f"Failed to read capability grants: {e}") from e
  try:
    # Every row of these keys, on or off: a row that is not enabled = true turns its key off; a config-only key
    # turned on is a package switch.
    rows = (
      await session.execute(
        text("""
          SELECT capability_key::text AS capability_key, enabled FROM company_capability_config
          WHERE company_id = CAST(:c AS uuid) AND capability_key = ANY(CAST(:keys AS text[]))
        """),
        {"c": str(company_id), "keys": [*unique, *config_only]},
      )
    ).all()
  except SQLAlchemyError as e:
    raise CapabilityResolutionError(f"Failed to read capability config: {e}") from e

  now = datetime.now(UTC)
  entitled = {k for k in unique if free or _is_bypassed_for(k)}
  entitled.update(g.capability_key for g in grants if _grant_is_active(g.expires_at, now))
  config_only_set = set(config_only)
  disabled_keys = [r.capability_key for r in rows if r.enabled is not True]
  return CapabilityAxes(
    entitled=frozenset(entitled),
    disabled=frozenset(k for k in disabled_keys if k not in config_only_set),
    disabled_config_keys=frozenset(k for k in disabled_keys if k in config_only_set),
    enabled_config_keys=frozenset(r.capability_key for r in rows if r.enabled is True and r.capability_key in config_only_set),
  )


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


class CapabilityRemediation(TypedDict):
  description: str


class CapabilityBlockedError(TypedDict):
  code: Literal["capability_blocked"]
  capability_blocked: Literal[True]
  capability: str
  message_sv: str
  message_en: str
  # The same call is refused until the plan (or the self-host's setup) changes.
  retryable: Literal[False]
  # Who lifts the block and where, for an agent to tell the user.
  remediation: CapabilityRemediation


def _blocked_remediation(key: str) -> CapabilityRemediation:
  """What lifts the block. An agent told only that a plan is needed has no next step: a person upgrades under
  Inställningar → Abonnemang, or on a self-host the operator adds the connector key, and the call waits for that.
  Accounted named itself and GNUBOK_CONNECTOR_KEY; Fortknox names itself and FORTKNOX_CONNECTOR_KEY, as the blocked
  copy does."""
  if is_self_hosted():
    description = (
      f"This installation has no connector key or own API credentials for {key}. Tell the user: the operator sets "
      + "FORTKNOX_CONNECTOR_KEY or the service's own credentials. Do not retry until they confirm."
    )
  else:
    description = (
      f"The company's plan does not include {key}. Tell the user: a person upgrades in Fortknox under Inställningar → "
      + "Abonnemang (/settings/billing). Do not retry until they confirm the upgrade."
    )
  return {"description": description}


def capability_blocked_error(key: str) -> CapabilityBlockedError:
  """Transport-free counterpart to capability_blocked_response (the MCP dispatcher, the pending-operation commit
  executor): same copy and the same capability_blocked marker."""
  return {
    "code": "capability_blocked",
    "capability_blocked": True,
    "capability": key,
    "message_sv": _blocked_message_sv(),
    "message_en": _blocked_message_en(),
    "retryable": False,
    "remediation": _blocked_remediation(key),
  }


class CapabilityBlockedRefusal(Exception):
  """capability_blocked_error as a raised value, for a tool that refuses by raising (a cross-company inner call, a
  feed backfill): the MCP error mapping answers it with the envelope the dispatcher's gate answers. `blocked` holds
  the fields; the message is the English copy."""

  def __init__(self, blocked: CapabilityBlockedError) -> None:
    super().__init__(blocked["message_en"])
    self.blocked = blocked
    self.code = blocked["code"]
    self.capability = blocked["capability"]


def capability_blocked_refusal(key: str) -> CapabilityBlockedRefusal:
  return CapabilityBlockedRefusal(capability_blocked_error(key))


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
  # The paid capabilities the company is entitled to before the enablement axis applies: `capabilities` plus the ones
  # company_capability_config turns off (the capabilities resolver needs the two apart to say why a module is
  # unavailable).
  entitled_capabilities: list[CapabilityKey]
  # Every company_capability_config key turned off, as read: capability keys and package switches alike. Empty when
  # the paywall is bypassed, which reads no config.
  disabled_config_keys: list[str]
  # Every company_capability_config key with enabled = true: a package switched on wins over a profile that leaves it
  # off. Empty when the paywall is bypassed.
  enabled_config_keys: list[str]

  def to_wire(self) -> dict[str, Any]:
    """The CompanyEntitlements shape the web company context reads (camelCase, ISO timestamps)."""
    return {
      "capabilities": list(self.capabilities),
      "trialEndsAt": _iso(self.trial_ends_at),
      "entitlementState": self.entitlement_state,
      "trialExpiredAt": _iso(self.trial_expired_at),
      "multiUser": {"state": self.multi_user.state, "graceEndsAt": self.multi_user.grace_ends_at},
      "coverage": {"kind": self.coverage.kind, "coveredUntil": _iso(self.coverage.covered_until)} if self.coverage is not None else None,
      "entitledCapabilities": list(self.entitled_capabilities),
      "disabledConfigKeys": list(self.disabled_config_keys),
      "enabledConfigKeys": list(self.enabled_config_keys),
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
    return CompanyEntitlements(list(PAID_CAPABILITIES), None, "paid", None, MultiUserAccess("entitled"), None, list(PAID_CAPABILITIES), [], [])
  if not is_uuid(str(company_id)):
    return CompanyEntitlements([], None, "none", None, MultiUserAccess("frozen"), None, [], [], [])

  # Self-hosted: every local capability (and every own-credentials connector key) is held outright; only the
  # remaining connector keys among the paid ones are read from grants.
  self_hosted = is_self_hosted()

  def self_host_local(k: str) -> bool:
    return not is_connector_capability(k) or has_own_credentials_for(k)

  local_paid = [k for k in PAID_CAPABILITIES if self_host_local(k)] if self_hosted else []
  queried_keys = [k for k in PAID_CAPABILITIES if not self_host_local(k)] if self_hosted else list(PAID_CAPABILITIES)

  cid = str(company_id)
  # Every config row, on or off (a handful per company at most): the rows turned off subtract below, the rows turned
  # on reach the capabilities resolver as package switches.
  config_rows = await _optional(
    session, "SELECT capability_key, enabled FROM company_capability_config WHERE company_id = CAST(:c AS uuid) ORDER BY capability_key", {"c": cid}
  )
  if is_everything_free():
    disabled = [c.capability_key for c in config_rows if c.enabled is not True]
    enabled = [c.capability_key for c in config_rows if c.enabled is True]
    held = [k for k in PAID_CAPABILITIES if k not in disabled]
    return CompanyEntitlements(held, None, "paid", None, MultiUserAccess("entitled"), None, list(PAID_CAPABILITIES), disabled, enabled)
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
    if not is_live_grant(row, now):
      continue
    entitled.add(row.capability_key)
    if row.source == "connector":
      has_active_connector_grant = True
    # A multi_user grant alone is a seat, not the paid product.
    covers = grant_coverage(row)
    if covers in ("trial", "seat"):
      continue
    has_active_non_trial_grant = True
    if covers == "subscription":
      has_active_stripe_grant = True
    elif covers == "team":
      has_active_team_grant = True
    else:
      has_active_agreement_grant = True
      if row.expires_at is not None and (agreement_covered_until is None or row.expires_at < agreement_covered_until):
        agreement_covered_until = row.expires_at

  # A row that is not enabled = true turns its key off.
  disabled_config_keys = [c.capability_key for c in config_rows if c.enabled is not True]
  enabled_config_keys = [c.capability_key for c in config_rows if c.enabled is True]
  entitled_capabilities = [k for k in PAID_CAPABILITIES if k in entitled]

  if self_hosted:
    # No trial on a self-host: 'paid' while a connector grant is active, 'none' otherwise. Disables still apply.
    for key in disabled_config_keys:
      entitled.discard(key)
    return CompanyEntitlements(
      [k for k in PAID_CAPABILITIES if k in entitled],
      None,
      "paid" if has_active_connector_grant else "none",
      None,
      # multi_user is a local capability: a self-host is never seat-gated.
      MultiUserAccess("entitled"),
      None,
      entitled_capabilities,
      disabled_config_keys,
      enabled_config_keys,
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
    return CompanyEntitlements(
      [], None, entitlement_state, trial_expired_at, multi_user, coverage, entitled_capabilities, disabled_config_keys, enabled_config_keys
    )

  # Subtract any explicitly-disabled (enablement axis).
  for key in disabled_config_keys:
    entitled.discard(key)

  return CompanyEntitlements(
    [k for k in PAID_CAPABILITIES if k in entitled],
    trial_ends_at,
    entitlement_state,
    trial_expired_at,
    multi_user,
    coverage,
    entitled_capabilities,
    disabled_config_keys,
    enabled_config_keys,
  )
