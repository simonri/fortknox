"""Port of src/lib/collections/flags.ts (early, for invoicing.api.16): the ONE place that decides whether collections work may
run. Routes, operations, the pending-operation commit path and crons all ask here.

- START paths begin new work: activation and its steps, handover (manual and batch), the `start` and `approve_step` case
  actions, delivery and its reachability lookup, the daily batch and its settings, and agent discovery of the start tools. Every
  gate must say yes: the installation kill switch (COLLECTIONS_ENABLED), the pilot list (COLLECTIONS_PILOT_COMPANIES), the
  ladder or delivery flag where it applies, the paid capability `collections`, and the company's own activation.
- OBLIGATION paths are duties toward work already handed over, plus anything that stops work. No gate here ever refuses them: a
  kill switch, a pilot removal or a lapsed plan must never silence forwarding while the provider keeps dunning the customer.
  has_collection_obligations says whether a company has any, so a UI with every start gate closed still shows what is open.

The environment, the company's facts and the decisions are mappings with the TypeScript's keys.
"""

from collections.abc import Mapping
from typing import Any, Literal, NotRequired, TypedDict

from api.common.zod import js_trim
from api.invoices.collections_errors import COLLECTIONS_DISABLED, COLLECTIONS_NOT_ACTIVE
from api.invoices.collections_port import CollectionsRoute
from api.mcp.connect_catalogue_contract import DELIVERY_START_OPERATIONS
from api.mcp.connect_collections_contract import COLLECTIONS_START_ACTIONS, COLLECTIONS_START_OPERATIONS
from api.settings import Environment, settings

# ── Installation flags ───────────────────────────────────────────────────────────────────────────────────────────


class CollectionsEnv(TypedDict):
  # COLLECTIONS_ENABLED: the installation kill switch for start work. Unset = off.
  enabled: bool
  # COLLECTIONS_PILOT_COMPANIES: comma-separated company ids, or `*` for every company. Unset = nobody.
  pilot: Literal["*"] | frozenset[str]
  # COLLECTIONS_LADDER_ENABLED: the daily batch and its settings. Unset = off.
  ladderEnabled: bool
  # COLLECTIONS_DELIVERY_ENABLED: delivery channels in the invoice editor. Unset = off.
  deliveryEnabled: bool
  # COLLECTIONS_FAKE_ADAPTER=1 outside production: new connection rows use the fake adapter.
  fakeAdapterRequested: bool


def _flag_on(value: str | None) -> bool:
  return js_trim(value or "").lower() in ("1", "true")


def _settings_env() -> dict[str, str | None]:
  return {
    "COLLECTIONS_ENABLED": settings.COLLECTIONS_ENABLED,
    "COLLECTIONS_PILOT_COMPANIES": settings.COLLECTIONS_PILOT_COMPANIES,
    "COLLECTIONS_LADDER_ENABLED": settings.COLLECTIONS_LADDER_ENABLED,
    "COLLECTIONS_DELIVERY_ENABLED": settings.COLLECTIONS_DELIVERY_ENABLED,
    "COLLECTIONS_FAKE_ADAPTER": settings.COLLECTIONS_FAKE_ADAPTER,
    "NODE_ENV": "production" if settings.ENV == Environment.production else None,
  }


def read_collections_env(env: Mapping[str, str | None] | None = None) -> CollectionsEnv:
  """readCollectionsEnv, from the settings (FORTKNOX_COLLECTIONS_*) unless a mapping with Accounted's names is given."""
  source = _settings_env() if env is None else env
  raw_pilot = js_trim(source.get("COLLECTIONS_PILOT_COMPANIES") or "")
  return {
    "enabled": _flag_on(source.get("COLLECTIONS_ENABLED")),
    "pilot": "*" if raw_pilot == "*" else frozenset(part for part in (js_trim(s) for s in raw_pilot.split(",")) if part),
    "ladderEnabled": _flag_on(source.get("COLLECTIONS_LADDER_ENABLED")),
    "deliveryEnabled": _flag_on(source.get("COLLECTIONS_DELIVERY_ENABLED")),
    "fakeAdapterRequested": js_trim(source.get("COLLECTIONS_FAKE_ADAPTER") or "") == "1" and source.get("NODE_ENV") != "production",
  }


def is_pilot_company(env: CollectionsEnv, company_id: str) -> bool:
  return env["pilot"] == "*" or company_id in env["pilot"]


def is_collections_enabled_for(env: CollectionsEnv, company_id: str) -> bool:
  """The kill switch and the pilot list: may this company start new work at all?"""
  return env["enabled"] and is_pilot_company(env, company_id)


# ── Company facts ────────────────────────────────────────────────────────────────────────────────────────────────


class CollectionsConnectionFacts(TypedDict):
  """The company's connection row, as far as gating and rendering need it (collection_connections)."""

  route: CollectionsRoute
  state: str
  subStatus: str | None
  health: Literal["ok", "degraded", "action_required"] | None
  distributionEnabled: bool
  # None until the admin has chosen.
  ladderMode: Literal["off", "staged"] | None
  # The provider's name as the catalogue gave it at activation (the fallback when the catalogue is down).
  displayName: str
  # The catalogue's provider slug stored at activation (the mark's fallback when the catalogue is down).
  providerRef: NotRequired[str | None]


class CollectionObligations(TypedDict):
  """Work the company owes or is owed at the provider, whatever the start gates say."""

  openCases: int
  unbookedCollectedPayments: int
  unbookedSettlements: int


NO_COLLECTION_OBLIGATIONS: CollectionObligations = {"openCases": 0, "unbookedCollectedPayments": 0, "unbookedSettlements": 0}


def has_collection_obligations(obligations: CollectionObligations) -> bool:
  return obligations["openCases"] > 0 or obligations["unbookedCollectedPayments"] > 0 or obligations["unbookedSettlements"] > 0


class CollectionsGateFacts(TypedDict):
  companyId: str
  # The paid capability `collections` (has_capability).
  capability: bool
  # A sandbox (demo) company (company_settings.is_sandbox). Absent = not one.
  sandbox: NotRequired[bool]
  connection: CollectionsConnectionFacts | None
  obligations: CollectionObligations


def is_sandbox_on_fake(facts: CollectionsGateFacts) -> bool:
  """A sandbox company whose connection runs on the fake provider, or would: a new row of a sandbox always gets route 'fake'.
  Such a company needs neither the paid capability nor a place on the pilot list; COLLECTIONS_ENABLED still decides for it."""
  connection = facts["connection"]
  return facts.get("sandbox") is True and (connection is None or connection["route"] == "fake")


def _start_open_for(env: CollectionsEnv, facts: CollectionsGateFacts) -> bool:
  return is_collections_enabled_for(env, facts["companyId"]) or (env["enabled"] and is_sandbox_on_fake(facts))


def _has_start_capability(facts: CollectionsGateFacts) -> bool:
  return facts["capability"] or is_sandbox_on_fake(facts)


# ── Paths and decisions ──────────────────────────────────────────────────────────────────────────────────────────

type CollectionsStartPath = Literal[
  # Consent, onboarding, provider terms and signature.
  "activation",
  # Hand an invoice over (manual).
  "handover",
  # Start reminders on a delivered invoice (case_action `start`).
  "case_start",
  # Approve a waiting reminder or collection notice (case_action `approve_step`).
  "case_approve_step",
  # The daily candidate batch, staged for approval.
  "daily_batch",
  # The ladder settings (batch on/off, days after due).
  "ladder_settings",
  # Turn delivery through the provider on in the company's settings.
  "delivery_settings",
  # Send an invoice by post, digital mailbox or e-invoice.
  "delivery_send",
  # Look up whether a debtor is reachable by a delivery method.
  "delivery_methods",
  # MCP and v1 discovery of the start tools.
  "tool_discovery",
  # Mark a customer "Skicka aldrig till inkasso" (or lift it): shown only while collections is offered.
  "customer_exclusion",
]
COLLECTIONS_START_PATHS: tuple[CollectionsStartPath, ...] = CollectionsStartPath.__value__.__args__

type CollectionsObligationPath = Literal[
  "payment_forwarding",
  "payment_revert",
  "credit_note_forwarding",
  "case_sync",
  "case_refresh",
  "case_pause",
  "case_resume",
  "case_withdraw",
  "case_dispute",
  "case_contest_dispute",
  "case_already_paid",
  "case_confirm_not_paid",
  "case_legal_action_decision",
  "bank_sweep_pause",
  "case_reconcile",
  "settlement_import",
  "settlement_booking",
  "collected_payment_booking",
  "case_card",
  "settlements_view",
  "activation_cancel",
  "disconnect",
]
COLLECTIONS_OBLIGATION_PATHS: tuple[CollectionsObligationPath, ...] = CollectionsObligationPath.__value__.__args__

type CollectionsPath = CollectionsStartPath | CollectionsObligationPath


def is_collections_start_path(path: str) -> bool:
  return path in COLLECTIONS_START_PATHS


class CollectionsGateDecision(TypedDict):
  allowed: bool
  # COLLECTIONS_DISABLED (503), CAPABILITY_REQUIRED (403: answer with the capability's paywall) or COLLECTIONS_NOT_ACTIVE (409).
  code: NotRequired[str]
  status: NotRequired[Literal[503, 403, 409]]


_ALLOWED: CollectionsGateDecision = {"allowed": True}
_DISABLED: CollectionsGateDecision = {"allowed": False, "code": COLLECTIONS_DISABLED, "status": 503}
_CAPABILITY_REQUIRED: CollectionsGateDecision = {"allowed": False, "code": "CAPABILITY_REQUIRED", "status": 403}
_NOT_ACTIVE: CollectionsGateDecision = {"allowed": False, "code": COLLECTIONS_NOT_ACTIVE, "status": 409}

_LADDER_PATHS: frozenset[str] = frozenset({"daily_batch", "ladder_settings"})
# Paths behind COLLECTIONS_DELIVERY_ENABLED.
_DELIVERY_FLAG_PATHS: frozenset[str] = frozenset({"delivery_settings", "delivery_send", "delivery_methods"})
# Paths that also need the company's own delivery opt-in (distribution_enabled).
_DELIVERY_PATHS: frozenset[str] = frozenset({"delivery_send", "delivery_methods"})
# Start paths that may run before the connection is active: activation itself, tool discovery and the customer flag.
_BEFORE_ACTIVATION: frozenset[str] = frozenset({"activation", "tool_discovery", "customer_exclusion"})


def collections_gate(path: CollectionsPath, facts: CollectionsGateFacts, env: CollectionsEnv) -> CollectionsGateDecision:
  """Whether a path may run now. Start paths check, in order: kill switch and pilot list (503), the ladder or delivery flag for
  their paths (503), the paid capability (403, before any Connect call), and the company's activation (409: an active
  connection, plus the company's delivery opt-in for sending and the methods lookup, and a staged ladder for the daily batch).
  Obligation paths are always allowed. A sandbox on the fake provider passes the pilot list and the capability, never the kill
  switch."""
  if not is_collections_start_path(path):
    return _ALLOWED
  if not _start_open_for(env, facts):
    return _DISABLED
  if path in _LADDER_PATHS and not env["ladderEnabled"]:
    return _DISABLED
  if path in _DELIVERY_FLAG_PATHS and not env["deliveryEnabled"]:
    return _DISABLED
  if not _has_start_capability(facts):
    return _CAPABILITY_REQUIRED
  if path in _BEFORE_ACTIVATION:
    return _ALLOWED

  connection = facts["connection"]
  if connection is None or connection["state"] != "active":
    return _NOT_ACTIVE
  if path in _DELIVERY_PATHS and not connection["distributionEnabled"]:
    return _NOT_ACTIVE
  if path == "daily_batch" and connection["ladderMode"] != "staged":
    return _NOT_ACTIVE
  return _ALLOWED


def is_start_operation(operation: str, action: str | None = None) -> bool:
  """Whether a contract operation begins new work (the start operations, and caseAction with a start action)."""
  return operation in COLLECTIONS_START_OPERATIONS or (operation == "caseAction" and action in COLLECTIONS_START_ACTIONS)


def is_delivery_start_operation(operation: str) -> bool:
  """Whether a delivery operation begins new work (send, and the methods lookup)."""
  return operation in DELIVERY_START_OPERATIONS


# ── What the UI renders ──────────────────────────────────────────────────────────────────────────────────────────

type CollectionsStartState = Literal["hidden", "upgrade", "activate", "ready"]
"""Where the start entry points stand for a company: hidden (start gates closed: render nothing), upgrade (enabled, but the
company lacks the paid capability), activate (capability, but no active connection), ready (everything says yes)."""


def collections_start_state(facts: CollectionsGateFacts, env: CollectionsEnv) -> CollectionsStartState:
  if not _start_open_for(env, facts):
    return "hidden"
  if not _has_start_capability(facts):
    return "upgrade"
  connection: Any = facts["connection"]
  return "ready" if connection is not None and connection["state"] == "active" else "activate"
