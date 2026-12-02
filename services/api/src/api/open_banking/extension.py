"""Enable Banking (PSD2): the integration's API routes (port of src/extensions/general/enable-banking/index.ts,
banking.api.03; the former extension is part of the banking module, enabled per deployment through api.integrations,
PLAN 4.8).

Served by the /extensions/ext dispatcher at /extensions/ext/enable-banking/<path>:

  GET    /banks               the supported banks (ASPSPs) for the company's PSU type
  GET    /reusable-sessions   live PSD2 sessions of the user's other companies with unclaimed accounts
  POST   /attach              attach the active company to such a session (no new BankID)
  POST   /connect             start (or renew in place) a bank authorization
  POST   /sync                "Synka nu": sync a connection's enabled accounts
  PATCH  /accounts            save the account selection and ledger mapping; the first save runs the initial backfill
  DELETE /disconnect          remove a connection ("Ta bort anslutningen")

Differences from the TS, each recorded in docs/port/DECISIONS.md:
- The dispatcher has already authenticated the user; `supabase.auth.getUser()` is the context's user_id (an empty one
  answers 401) and `ctx.companyId` its company_id (an empty one answers 400).
- Each Supabase call committed on its own. Here the writes the TS committed before going on (the zombie sweep, the
  reconnect state, the selection save, the attachment, the disconnect, the /sync courtesy lease hold, the backfill's
  lease claim) commit the request session at that point, so a later failure cannot take them back and the other syncs
  see the lease at once.
- The accounts of one connection sync in order on the request session (api.open_banking.sync_all; the TS ran them
  with Promise.all): every account still runs when one fails, and the first error by account order is raised after.
- The inline backfill's 60 s race bounds the account syncs only, as the TS's did. When it is lost the cancelled syncs
  are rolled back and run again as a worker job (open_banking.continue_initial_backfill), the TS's syncPromise left
  running past the response; the response is the same INITIAL_SYNC_TIMEOUT.
- The extension registers the `triggerConnectionSync` service (api.open_banking.trigger_sync, lib/trigger-sync.ts
  ported early).
"""

import asyncio
import json
import math
import re
import time
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.auth.rate_limit_http import check_rate_limit
from api.cash_accounts import configuration
from api.cash_accounts import service as cash_accounts_service
from api.cash_accounts.ledger_slots import normalize_iban
from api.common import zod
from api.common.errors import error_response
from api.common.js_error import UNDEFINED, truthy
from api.common.js_json import js_to_number, json_parse
from api.common.js_regex import js_re
from api.common.zod import ZodModel, safe_parse
from api.companies import trusted_origin
from api.companies.capabilities import require_capability
from api.companies.entitlement_keys import CAPABILITY
from api.events.types import BankConnectionAccountSelectionChanged, BankConnectionConsentGranted, event
from api.integrations.types import ApiRouteDefinition, Extension, ExtensionContext, SettingsPanelDefinition
from api.money import js_math_round
from api.open_banking import api_client, retire_connection, session_sharing
from api.open_banking import sync_lease as lease
from api.open_banking.api_client import (
  BANK_UNAVAILABLE_MESSAGE,
  CONNECTOR_UNAVAILABLE_MESSAGE,
  REAUTH_REQUIRED_MESSAGE,
  SYNC_FAILED_MESSAGE,
  AspspUnavailableError,
  ConnectorSyncError,
  SessionExpiredError,
)
from api.open_banking.bank_sync import (
  BankSyncResultObsoleteError,
  is_bank_route_unresolved,
  is_bank_routing_conflict,
  persist_bank_route_needs_configuration,
  persist_bank_sync_failure,
  persist_bank_sync_result,
)
from api.open_banking.claimed_accounts import has_selectable_accounts
from api.open_banking.connect_proxy import hosted_eb_callback
from api.open_banking.initial_sync_error import INITIAL_SYNC_DEFERRED, INITIAL_SYNC_TIMEOUT
from api.open_banking.mirror_card_account import is_mirror_card_account
from api.open_banking.prefill_credentials import build_prefilled_credentials, wants_company_id
from api.open_banking.rate_limit_message import rate_limit_messages, retry_after_seconds
from api.open_banking.sync_all import CONTINUE_INITIAL_BACKFILL_ACTOR, sync_all_accounts
from api.open_banking.sync_failure_event import emit_bank_sync_failed
from api.open_banking.trigger_sync import trigger_connection_sync
from api.reconciliation import service as reconciliation

# error_response logs through structlog; the handlers' own lines go to ctx.log as the TS's did.
_error_log = structlog.get_logger("enable-banking")

# Per-user limits keep one tenant from spamming any single bank handler. Sliding 60 s windows.
RATE_LIMIT_ACCOUNTS = {"max_requests": 20, "window_ms": 60_000}
RATE_LIMIT_SYNC = {"max_requests": 10, "window_ms": 60_000}
RATE_LIMIT_DISCONNECT = {"max_requests": 10, "window_ms": 60_000}
RATE_LIMIT_ATTACH = {"max_requests": 10, "window_ms": 60_000}

MAX_ENABLED_UIDS = 50
STALE_PENDING_THRESHOLD_MS = 30 * 1000
"""Long enough to cover the redirect handoff, short enough that an abandoned attempt doesn't block the user."""
INITIAL_SYNC_TIMEOUT_S = 60.0

_DAY_MS = 24 * 60 * 60 * 1000
_BAS_ACCOUNT_PATTERN = re.compile(r"^19[0-9]{2}\Z")
_ISO_DAY = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_JS_SPACES = js_re(r"\s+")

_FALLBACK_BANKS = [
  {"name": "Nordea", "country": "SE", "bic": "NDEASESS"},
  {"name": "SEB", "country": "SE", "bic": "ESSESESS"},
  {"name": "Swedbank", "country": "SE", "bic": "SWEDSESS"},
  {"name": "Handelsbanken", "country": "SE", "bic": "HANDSESS"},
]


# ── Shared helpers ────────────────────────────────────────────────────────────────────────────────────────────────


def _now_ms() -> float:
  return time.time() * 1000


def _iso(ms: float) -> str:
  """new Date(ms).toISOString()."""
  return datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _iso_day(ms: float) -> str:
  """new Date(ms).toISOString().split('T')[0]: RangeError on an invalid time, as the TS threw."""
  if not math.isfinite(ms):
    raise ValueError("Invalid time value")
  return _iso(ms).split("T")[0]


def _json(body: Any, status: int = 200, headers: dict[str, str] | None = None) -> JSONResponse:
  return JSONResponse(body, status_code=status, headers=headers)


def _prop(value: Any, key: str) -> Any:
  """`value?.[key]` on a parsed JSON value: UNDEFINED when the key is absent or the value is not an object."""
  if isinstance(value, dict):
    return value.get(key, UNDEFINED)
  return UNDEFINED


def _to_number(value: Any) -> float:
  """ToNumber for a JSON value (Math.min/Math.max coercion)."""
  if value is None:
    return 0.0
  if isinstance(value, bool):
    return 1.0 if value else 0.0
  if isinstance(value, int | float):
    return float(value)
  if isinstance(value, str):
    return js_to_number(value)
  if isinstance(value, list):
    if not value:
      return 0.0
    return _to_number(value[0]) if len(value) == 1 and not isinstance(value[0], list | dict) else math.nan
  return math.nan


def _js_min(*values: float) -> float:
  return math.nan if any(math.isnan(v) for v in values) else min(values)


def _js_max(*values: float) -> float:
  return math.nan if any(math.isnan(v) for v in values) else max(values)


async def _read_json(request: Request) -> Any:
  """`await request.json()`: raises on a body that is not JSON, as the TS did."""
  return json_parse(await request.body())


async def _read_json_or_null(request: Request) -> Any:
  """`await request.json().catch(() => null)`."""
  try:
    return await _read_json(request)
  except ValueError:
    return None


def _user(ctx: ExtensionContext | None) -> str | None:
  return ctx.user_id if ctx is not None and ctx.user_id else None


def _company(ctx: ExtensionContext | None) -> str | None:
  return ctx.company_id if ctx is not None and ctx.company_id else None


def _unauthorized() -> JSONResponse:
  return _json({"error": "Unauthorized"}, 401)


def _company_required() -> JSONResponse:
  return _json({"error": "Company context required"}, 400)


def _error(ctx: ExtensionContext, error: Any) -> JSONResponse:
  return error_response(error, _error_log, request_id=ctx.request_id)


async def _fetch_one(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  """`.single()` / `.maybeSingle()`: the row, or None on no row or any database error (the TS read data only)."""
  try:
    async with session.begin_nested():
      row = (await session.execute(text(sql), params)).mappings().first()
  except DBAPIError:
    return None
  return dict(row) if row is not None else None


def _stored_accounts(value: Any) -> list[dict[str, Any]]:
  """`(connection.accounts_data as StoredAccount[] || []).map(a => ({ ...a }))`."""
  if isinstance(value, str):
    value = json.loads(value)
  return [dict(a) for a in value] if isinstance(value, list) else []


def _iso_or_none(value: Any) -> str | None:
  if value is None:
    return None
  if isinstance(value, datetime):
    return value.astimezone(UTC).isoformat()
  return str(value)


def _bank_rate_limited_response(connection_id: str, until: float, now: float) -> JSONResponse:
  """429 BANK_RATE_LIMITED for the manual sync: the same answer whether the bank just refused or a held cooldown
  stopped the call before it was made. `error` is Swedish because both sync buttons toast it verbatim."""
  messages = rate_limit_messages(until, now)
  seconds = retry_after_seconds(until, now)
  return _json(
    {
      "error": messages["sv"],
      "error_en": messages["en"],
      "code": "BANK_RATE_LIMITED",
      "retryable": True,
      "connection_id": connection_id,
      "next_allowed_at": _iso(until),
      "retry_after_seconds": seconds,
    },
    429,
    {"Retry-After": str(seconds)},
  )


async def _sie_overlap(session: AsyncSession, company_id: str, from_date: str) -> dict[str, Any] | None:
  """A completed SIE import whose fiscal year reaches into the sync range: auto-categorization would double-book."""
  return await _fetch_one(
    session,
    """SELECT id FROM sie_imports WHERE company_id = :c AND status = 'completed'
        AND fiscal_year_end >= CAST(CAST(:f AS text) AS date) LIMIT 1""",
    {"c": company_id, "f": from_date},
  )


async def _is_viewer(session: AsyncSession, company_id: str, user_id: str) -> bool:
  membership = await _fetch_one(session, "SELECT role FROM company_members WHERE company_id = :c AND user_id = :u", {"c": company_id, "u": user_id})
  return bool(membership) and membership.get("role") == "viewer"  # type: ignore[union-attr]


# ── GET /banks ───────────────────────────────────────────────────────────────────────────────────────────────────


async def list_banks(_request: Request, ctx: ExtensionContext | None) -> Response:
  try:
    # PSU type from the company's entity type.
    psu_type = "business"
    if ctx is not None and ctx.company_id:
      company = await _fetch_one(ctx.session, "SELECT entity_type FROM companies WHERE id = :c", {"c": ctx.company_id})
      if company and company.get("entity_type") == "enskild_firma":
        psu_type = "personal"

    aspsps = await api_client.get_aspsps("SE", psu_type)
    banks = [{k: aspsp[k] for k in ("name", "country", "logo", "bic") if k in aspsp} for aspsp in aspsps]
    return _json({"banks": banks, "psu_type": psu_type, "sandbox": api_client.is_sandbox_mode()})
  except Exception as error:
    if ctx is not None:
      ctx.log.error("Error fetching banks:", {"error": str(error)})  # noqa: TRY400 - the TS log.error
    return _json({"banks": _FALLBACK_BANKS, "sandbox": api_client.is_sandbox_mode()})


# ── GET /reusable-sessions ───────────────────────────────────────────────────────────────────────────────────────


async def list_reusable_sessions(_request: Request, ctx: ExtensionContext | None) -> Response:
  """Live PSD2 sessions the user already holds in their OTHER companies that still have unclaimed accounts. Several
  ASPSPs allow one active AIS session per PSU, so authorizing the same bank again for a second company kills the first
  company's feed. An empty list is the normal case and renders no offer."""
  user_id = _user(ctx)
  if user_id is None or ctx is None:
    return _unauthorized()
  company_id = _company(ctx)
  if company_id is None:
    return _company_required()

  try:
    sessions = await session_sharing.find_reusable_sessions(ctx.session, user_id, company_id)
    # Never ship session_id to the browser: it is the bearer of the PSD2 consent. The client posts back the source
    # connection id, which is re-validated server-side on attach.
    return _json(
      {
        "sessions": [
          {
            "connection_id": s["connectionId"],
            "company_id": s["companyId"],
            "company_name": s["companyName"],
            "bank_name": s["bankName"],
            "consent_expires": s["consentExpires"],
            "available_account_count": len(s["availableAccounts"]),
          }
          for s in sessions
        ]
      }
    )
  except Exception as error:
    ctx.log.error("[enable-banking] Failed to list reusable sessions", {"error": str(error)})  # noqa: TRY400 - the TS log.error
    return _json({"sessions": []})


# ── POST /attach and DELETE /disconnect bodies ───────────────────────────────────────────────────────────────────


class _ConnectionBody(ZodModel):
  """`z.object({ connection_id: z.uuid() })`."""

  connection_id: Annotated[str, zod.uuid()]


# ── POST /attach ─────────────────────────────────────────────────────────────────────────────────────────────────


async def attach_session(request: Request, ctx: ExtensionContext | None) -> Response:
  """Attach the ACTIVE company to a session authorized for another of the user's companies. No BankID, no new /auth
  call, nothing revoked: the new row shares session_id + consent_expires and carries only the accounts no company has
  claimed. Lands in 'pending_selection' so the account picker does the ledger mapping."""
  user_id = _user(ctx)
  if user_id is None or ctx is None:
    return _unauthorized()
  company_id = _company(ctx)
  if company_id is None:
    return _company_required()

  blocked = await require_capability(ctx.session, company_id, CAPABILITY.bank_sync)
  if blocked is not None:
    return blocked

  rl = await check_rate_limit(prefix="enable-banking:attach", identifier=user_id, **RATE_LIMIT_ATTACH)
  if not rl.ok:
    return rl.response  # type: ignore[return-value]

  parsed = safe_parse(_ConnectionBody, await _read_json_or_null(request))
  if not parsed.success:
    return _error(ctx, parsed.error)
  connection_id = parsed.data.connection_id

  try:
    # The checked insertion validates both memberships, source ownership, live consent and every visible company
    # claim under ordered locks. Its receipt contains no upstream session identifier.
    created = await configuration.attach_shared_bank_session(ctx.session, company_id, user_id, connection_id)
    await ctx.session.commit()

    ctx.log.info(
      "[enable-banking] Attached company to an existing PSD2 session",
      {
        "connectionId": created["connection_id"],
        "sourceConnectionId": connection_id,
        "companyId": company_id,
        "bankName": created.get("bank_name"),
        "accountCount": created["account_count"],
      },
    )

    # This company gains access to bank data, so it is a consent grant from an audit standpoint even though no new
    # consent was signed (ASVS V16 / GDPR Art.30), the same event the callback emits.
    try:
      await ctx.emit(
        event(
          BankConnectionConsentGranted(
            connection_id=created["connection_id"],
            bank_name=created.get("bank_name"),
            account_count=created["account_count"],
            consent_expires_at=created.get("consent_expires"),
            user_id=user_id,
            company_id=company_id,
          )
        )
      )
    except Exception as emit_error:
      ctx.log.error("[enable-banking] Failed to emit consent_granted on attach", {"error": str(emit_error)})  # noqa: TRY400 - the TS log.error

    return _json({"connection_id": created["connection_id"], "account_count": created["account_count"]})
  except Exception as error:
    return _error(ctx, error)


# ── POST /connect ────────────────────────────────────────────────────────────────────────────────────────────────


async def connect_bank(request: Request, ctx: ExtensionContext | None) -> Response:
  user_id = _user(ctx)
  if user_id is None or ctx is None:
    return _unauthorized()
  company_id = _company(ctx)
  if company_id is None:
    return _company_required()
  session = ctx.session
  log = ctx.log

  blocked = await require_capability(session, company_id, CAPABILITY.bank_sync)
  if blocked is not None:
    return blocked

  body = await _read_json(request)
  if body is None:
    raise TypeError("Cannot destructure property 'aspsp_name' of '(intermediate value)' as it is null.")
  aspsp_name = _prop(body, "aspsp_name")
  aspsp_country = _prop(body, "aspsp_country")
  explicit_psu_type = _prop(body, "psu_type")
  reconnect_id = _prop(body, "connection_id")
  force_new = _prop(body, "force_new")

  # Reconnect mode: re-authorize an EXISTING connection in place (no disconnect required). A fresh connect still
  # needs the bank name + country.
  is_reconnect = truthy(reconnect_id)
  if not is_reconnect and (not truthy(aspsp_name) or not truthy(aspsp_country)):
    return _json({"error": "aspsp_name and aspsp_country are required"}, 400)

  try:
    # For a reconnect, load the existing connection (company-scoped) to reuse its bank identity.
    existing: dict[str, Any] | None = None
    if is_reconnect:
      existing = await _fetch_one(
        session,
        "SELECT id, bank_name, provider, session_id, psu_type FROM bank_connections WHERE id = CAST(:id AS uuid) AND company_id = :c",
        {"id": reconnect_id if isinstance(reconnect_id, str) else json.dumps(reconnect_id), "c": company_id},
      )
      if existing is None:
        return _json({"error": "Connection not found"}, 404)

    # The aspsp identity. For a reconnect the bank is known: derive it from the stored row and IGNORE the client's
    # aspsp_name/aspsp_country (ASVS V8.2.1/V4.5). The provider slug ends with the country code, e.g. "nordea-se".
    if is_reconnect:
      assert existing is not None
      resolved_aspsp_name = existing.get("bank_name")
      provider = existing.get("provider")
      resolved_aspsp_country = (provider.split("-")[-1].upper() if isinstance(provider, str) else "") or "SE"
    else:
      resolved_aspsp_name = aspsp_name
      resolved_aspsp_country = aspsp_country
    if not truthy(resolved_aspsp_name):
      return _json({"error": "aspsp_name and aspsp_country are required"}, 400)

    # entity_type decides the default PSU type; org_number is the företags-ID some banks ask for on Enable Banking's
    # page. Read once, and only when one of them is needed.
    company_row: dict[str, Any] | None | Any = UNDEFINED

    async def load_company() -> dict[str, Any] | None:
      nonlocal company_row
      if company_row is UNDEFINED:
        company_row = await _fetch_one(session, "SELECT entity_type, org_number FROM companies WHERE id = :c", {"c": company_id})
      return company_row  # type: ignore[no-any-return]

    # PSU type: explicit override > stored type (reconnect) > company entity_type > 'business'. Reusing the stored
    # type on reconnect keeps a working 'personal' connection personal across consent renewals.
    psu_type = "business"
    if explicit_psu_type in ("personal", "business"):
      psu_type = explicit_psu_type
    elif is_reconnect and existing is not None and existing.get("psu_type") in ("personal", "business"):
      psu_type = existing["psu_type"]
    elif ((await load_company()) or {}).get("entity_type") == "enskild_firma":
      psu_type = "personal"

    # The bank's preferred auth method: only hidden DECOUPLED methods applicable to this PSU type are pinned
    # (Handelsbanken's Mobile BankID); other banks get None so their own default flow runs.
    preferred_method = await api_client.get_preferred_auth_method_details(resolved_aspsp_name, resolved_aspsp_country, psu_type)
    auth_method = preferred_method.get("name") if preferred_method else None

    # Prefill what the ledger already knows (the organisationsnummer as företags-ID). The value stays out of the log.
    credentials = None
    if wants_company_id(preferred_method):
      company = (await load_company()) or {}
      credentials = build_prefilled_credentials(preferred_method, {"org_number": company.get("org_number"), "entity_type": company.get("entity_type")})

    # The chosen method's metadata, so the logs can verify per-bank pinning. A pinned method with no psu_types applies
    # to all PSU types and logs '(all)'; '(aspsp default)' is reserved for the unpinned case.
    method = preferred_method or {}
    log.info(
      "[enable-banking] Starting bank connection",
      {
        "user_id": user_id,
        "bank": resolved_aspsp_name,
        "country": resolved_aspsp_country,
        "psu_type": psu_type,
        "auth_method": auth_method if auth_method is not None else "(aspsp default)",
        "credentials_prefilled": list(credentials) if credentials else [],
        "auth_method_approach": method["approach"] if method.get("approach") is not None else "(aspsp default)",
        "auth_method_hidden": method["hidden_method"] if method.get("hidden_method") is not None else "(aspsp default)",
        "auth_method_psu_types": (method["psu_types"] if method.get("psu_types") is not None else "(all)") if preferred_method else "(aspsp default)",
        "reconnect": is_reconnect,
      },
    )

    if not is_reconnect:
      # Reject while a recent pending connection for this bank exists (double-click races confuse the bank's consent
      # flow). Skipped for reconnect: that deliberately re-authorizes a known row.
      recent_pending = await _fetch_one(
        session,
        """SELECT id, created_at FROM bank_connections WHERE company_id = :c AND bank_name = :b AND status = 'pending'
            ORDER BY created_at DESC LIMIT 1""",
        {"c": company_id, "b": resolved_aspsp_name},
      )
      if recent_pending:
        created_at = recent_pending["created_at"]
        pending_age = _now_ms() - created_at.timestamp() * 1000
        if pending_age < STALE_PENDING_THRESHOLD_MS:
          log.info("[enable-banking] Rejecting duplicate connect: recent pending exists", {"existing_id": str(recent_pending["id"]), "age_ms": pending_age})
          return _json({"error": "En anslutning pågår redan. Vänta och försök igen."}, 409)

      # Sweep failed attempts that never became a live connection: stale 'pending' rows and 'error' rows left by
      # earlier denied/failed connects. DELETE, not 'error': a parked 'error' row renders forever as an "Åtgärd krävs"
      # card. The session_id/accounts_data guards protect established connections.
      swept_rows: list[Any] = []
      try:
        async with session.begin_nested():
          swept_rows = (
            await session.execute(
              text("""DELETE FROM bank_connections WHERE company_id = :c AND bank_name = :b AND status IN ('pending', 'error')
                       AND session_id IS NULL AND accounts_data IS NULL RETURNING id"""),
              {"c": company_id, "b": resolved_aspsp_name},
            )
          ).all()
        await session.commit()
      except DBAPIError:
        swept_rows = []
      if swept_rows:
        log.info("[enable-banking] Swept never-activated connection attempts", {"count": len(swept_rows), "bank": resolved_aspsp_name})

      # A fresh connect while a DEAD-BUT-ESTABLISHED connection to the same bank exists (expired/error/
      # pending_selection) is almost always a renewal that belongs on the reconnect path: 409 with the existing id.
      # An ACTIVE row never triggers the guard (two logins at one bank, disjoint account sets). force_new is the
      # deliberate escape hatch. Runs AFTER the sweep so a never-activated zombie cannot block a fresh connect.
      if force_new is not True:

        async def find_established_row() -> dict[str, Any] | None:
          return await _fetch_one(
            session,
            """SELECT id, status, consent_expires, accounts_data FROM bank_connections
                WHERE company_id = :c AND bank_name = :b AND status IN ('expired', 'error', 'pending_selection')
                ORDER BY created_at DESC LIMIT 1""",
            {"c": company_id, "b": resolved_aspsp_name},
          )

        established_row = await find_established_row()

        # A connection waiting for account selection that leaves nothing to pick (the consent reached only accounts
        # another company books, or none) is not one to finish or renew: this login replaces it, removed the way
        # "Ta bort anslutningen" removes it. Bounded so a removal that did not take cannot spin.
        removed = 0
        while (
          removed < 3
          and established_row is not None
          and established_row.get("status") == "pending_selection"
          and not has_selectable_accounts(_accounts_value(established_row.get("accounts_data")))
        ):
          accounts_value = _accounts_value(established_row.get("accounts_data"))
          log.info(
            "[enable-banking] Fresh connect replaces a connection with nothing to pick",
            {
              "existing_id": str(established_row["id"]),
              "bank": resolved_aspsp_name,
              "account_count": len(accounts_value) if isinstance(accounts_value, list) else 0,
            },
          )
          try:
            await retire_connection.retire_bank_connection(session, company_id, user_id, str(established_row["id"]), log, ctx.emit)
          except Exception as error:
            return _error(ctx, error)
          established_row = await find_established_row()
          removed += 1

        # A 'pending_selection' row is not dead: the bank is authorized and only the account choice is missing. Name
        # the real next step and hand back the row id. Kept a 409 on purpose (a stale client would navigate to an
        # undefined authorization_url on a 200). A row whose consent has lapsed falls through to the renewal answer.
        waiting_row = established_row
        consent_expires = waiting_row.get("consent_expires") if waiting_row else None
        consent_still_valid = consent_expires is None or consent_expires.timestamp() * 1000 > _now_ms()
        if waiting_row is not None and waiting_row.get("status") == "pending_selection" and consent_still_valid:
          log.info(
            "[enable-banking] Fresh connect meets a connection waiting for account selection",
            {"existing_id": str(waiting_row["id"]), "bank": resolved_aspsp_name},
          )
          return _json(
            {
              "error": f"Du har redan anslutit {resolved_aspsp_name}. Välj vilka konton som ska synkas för att slutföra kopplingen.",
              "code": "PENDING_SELECTION",
              "existing_connection_id": str(waiting_row["id"]),
            },
            409,
          )

        if established_row is not None:
          log.info(
            "[enable-banking] Rejecting fresh connect: dead connection needs renewal",
            {"existing_id": str(established_row["id"]), "existing_status": established_row.get("status"), "bank": resolved_aspsp_name},
          )
          return _json(
            {
              "error": f"Du har redan en koppling till {resolved_aspsp_name} som behöver förnyas. Använd Förnya samtycke på kopplingen i stället.",
              "code": "EXISTING_CONNECTION",
              "existing_connection_id": str(established_row["id"]),
            },
            409,
          )

    redirect_url = hosted_eb_callback()

    # The host the user started from: the callback reads it back to return the browser home. An unregistered Host
    # header, or a failed lookup, collapses to the canonical origin.
    oauth_origin = await trusted_origin.resolve_request_app_origin(request, on_lookup_failure="canonical", session=session)

    # Cryptographic state token for CSRF protection.
    oauth_state = str(uuid.uuid4())

    if is_reconnect and existing is not None:
      # Persist the CSRF state to the existing row BEFORE asking the bank, so once the bank holds a session bound to
      # this state a matching row exists. Reuse the SAME row and keep status 'expired' (not 'pending': the cron deletes
      # stale pending rows). session_id is deliberately KEPT: the callback carries the renewed consent across to
      # sibling companies sharing it.
      try:
        async with session.begin_nested():
          await session.execute(
            text("""UPDATE bank_connections SET oauth_state = :s, oauth_origin = :o, status = 'expired', error_message = NULL, psu_type = :p
                     WHERE id = :id AND company_id = :c"""),
            {"s": oauth_state, "o": oauth_origin, "p": psu_type, "id": str(existing["id"]), "c": company_id},
          )
        await session.commit()
      except DBAPIError as state_error:
        message = str(state_error.orig)
        log.error(  # noqa: TRY400 - the TS log.error
          "[enable-banking] Database error staging reconnect state",
          {"errorMessage": message, "errorCode": getattr(state_error.orig, "sqlstate", None), "connection_id": str(existing["id"]), "user_id": user_id},
        )
        raise RuntimeError(f"Failed to update connection: {message}") from state_error

      started = await api_client.start_authorization(
        resolved_aspsp_name, resolved_aspsp_country, redirect_url, oauth_state, psu_type, auth_method, company_id, credentials
      )

      # Record the bank's authorization_id for audit. The callback matches on oauth_state alone, so a failure here
      # cannot orphan the flow: log and continue.
      try:
        async with session.begin_nested():
          await session.execute(
            text("UPDATE bank_connections SET authorization_id = :a WHERE id = :id AND company_id = :c"),
            {"a": started.get("authorization_id"), "id": str(existing["id"]), "c": company_id},
          )
      except DBAPIError as auth_id_error:
        log.warn(
          "[enable-banking] Could not persist authorization_id on reconnect (non-fatal)",
          {"errorMessage": str(auth_id_error.orig), "connection_id": str(existing["id"])},
        )

      return _json({"connection_id": str(existing["id"]), "authorization_url": started.get("url")})

    # Fresh connect: create the bank authorization, then persist the new row carrying its oauth_state.
    started = await api_client.start_authorization(
      resolved_aspsp_name, resolved_aspsp_country, redirect_url, oauth_state, psu_type, auth_method, company_id, credentials
    )

    provider_slug = f"{_JS_SPACES.sub('-', str(resolved_aspsp_name).lower())}-{str(resolved_aspsp_country).lower()}"
    try:
      async with session.begin_nested():
        inserted = (
          (
            await session.execute(
              text("""INSERT INTO bank_connections (company_id, user_id, provider, bank_name, authorization_id, oauth_state, oauth_origin, status, psu_type)
                       VALUES (:c, :u, :provider, :b, :a, :s, :o, 'pending', :p) RETURNING id"""),
              {
                "c": company_id,
                "u": user_id,
                "provider": provider_slug,
                "b": resolved_aspsp_name,
                "a": started.get("authorization_id"),
                "s": oauth_state,
                "o": oauth_origin,
                "p": psu_type,
              },
            )
          )
          .mappings()
          .one()
        )
    except DBAPIError as insert_error:
      message = str(insert_error.orig)
      log.error(  # noqa: TRY400 - the TS log.error
        "[enable-banking] Database error storing connection",
        {"errorMessage": message, "errorCode": getattr(insert_error.orig, "sqlstate", None), "user_id": user_id, "bank": resolved_aspsp_name},
      )
      raise RuntimeError(f"Failed to store connection: {message}") from insert_error

    return _json({"connection_id": str(inserted["id"]), "authorization_url": started.get("url")})
  except Exception as error:
    log.error(  # noqa: TRY400 - the TS log.error
      "[enable-banking] Connect handler error",
      {"message": str(error), "name": type(error).__name__, "user_id": user_id, "aspsp_name": aspsp_name, "aspsp_country": aspsp_country},
    )
    return _json({"error": str(error) or "Connection failed"}, 500)


def _accounts_value(value: Any) -> Any:
  """accounts_data as the client read it (a jsonb array, or whatever else the column holds)."""
  return json.loads(value) if isinstance(value, str) else value


# ── POST /sync ───────────────────────────────────────────────────────────────────────────────────────────────────


async def sync_connection(request: Request, ctx: ExtensionContext | None) -> Response:
  user_id = _user(ctx)
  if user_id is None or ctx is None:
    return _unauthorized()
  company_id = _company(ctx)
  if company_id is None:
    return _company_required()
  session = ctx.session
  log = ctx.log

  blocked = await require_capability(session, company_id, CAPABILITY.bank_sync)
  if blocked is not None:
    return blocked

  rl = await check_rate_limit(prefix="enable-banking:sync", identifier=user_id, **RATE_LIMIT_SYNC)
  if not rl.ok:
    return rl.response  # type: ignore[return-value]

  # Default 120 days: most callers (Sync Now, post-activation gap fill) want a deep refresh. The bank may cap at ~90
  # days without fresh SCA: asking for more is harmless.
  body = await _read_json(request)
  if body is None:
    raise TypeError("Cannot destructure property 'connection_id' of '(intermediate value)' as it is null.")
  connection_id = _prop(body, "connection_id")
  raw_days_back = _prop(body, "days_back")
  days_back = _js_min(_js_max(1.0, _to_number(120 if raw_days_back is UNDEFINED else raw_days_back)), 365.0)

  connection = await _fetch_one(
    session,
    "SELECT * FROM bank_connections WHERE id = CAST(:id AS uuid) AND company_id = :c",
    {"id": connection_id if isinstance(connection_id, str) else json.dumps(None if connection_id is UNDEFINED else connection_id), "c": company_id},
  )
  if connection is None:
    return _json({"error": "Connection not found"}, 404)
  connection["id"] = str(connection["id"])
  log_connection_id = connection_id if connection_id is not UNDEFINED else None

  # 'error' is retryable: a transient upstream failure parks the connection in 'error' while the PSD2 session is still
  # alive. 'expired' stays rejected: a dead consent needs re-authorization via /connect.
  if connection["status"] not in ("active", "error"):
    return _json({"error": "Connection is not active"}, 400)

  # The bank rate-limited this consent: a call it will refuse only spends quota, so this one is answered from the held
  # cooldown.
  rate_limited_until = lease.rate_limit_hold_until(connection, _now_ms())
  if rate_limited_until is not None:
    return _bank_rate_limited_response(connection["id"], rate_limited_until, _now_ms())

  sync_started_at = _iso(_now_ms())
  try:
    # Sync only the enabled subset (undefined enabled === true for rows that predate the per-account toggle).
    all_accounts = _stored_accounts(connection.get("accounts_data"))
    accounts = [a for a in all_accounts if a.get("enabled") is not False]
    if not accounts:
      return _json({"error": 'Inga konton är valda för synkning. Öppna "Hantera konton" för att aktivera minst ett.'}, 400)

    # Hold the shared sync lease without checking it: a person asking for a sync is never put on a cooldown, but the
    # cron and the agent-triggered sync stay off this connection meanwhile. Best effort. Committed at once, as the TS's
    # write was: the other syncs' lease claims must see it, and an uncommitted hold would keep the row locked for the
    # whole bank sync.
    try:
      async with session.begin_nested():
        await lease.hold_sync_lease(session, {"connectionId": connection["id"]}, _now_ms() + lease.SYNC_COOLDOWN_MS)
      await session.commit()
    except Exception as lease_error:
      log.warn("[enable-banking] Sync: could not hold the sync lease", {"connection_id": log_connection_id, "message": str(lease_error)})

    to_date = _iso_day(_now_ms())
    from_date = _iso_day(_now_ms() - days_back * _DAY_MS)
    ingest_fn = ctx.services.ingest_transactions if ctx.services is not None else None

    # SIE overlap: skip auto-categorization when the range overlaps a completed SIE import (double-booking).
    # Reconciliation still links bank transactions to existing GL lines.
    sie_overlap = await _sie_overlap(session, company_id, from_date)
    # Viewers get rawInsertOnly (no categorization).
    is_viewer = await _is_viewer(session, company_id, user_id)

    # strategy=longest when the caller asks for >= 30 days of history.
    sync_options: dict[str, Any] = {
      **({"skipAutoCategorization": True} if sie_overlap else {}),
      **({"rawInsertOnly": True} if is_viewer else {}),
      **({"strategy": "longest"} if days_back >= 30 else {}),
    }
    if sie_overlap:
      log.info(
        "SIE import overlap detected: suppressing auto-categorization", {"sieImportId": str(sie_overlap["id"]), "fromDate": from_date, "toDate": to_date}
      )

    results = await sync_all_accounts(session, company_id, user_id, connection["id"], accounts, from_date, to_date, ingest_fn, sync_options)
    total_imported = sum(r["imported"] for r in results)
    total_duplicates = sum(r["duplicates"] for r in results)

    # On SIE overlap, a batch reconciliation sweep (one scoped run per enabled cash account, issue #1298). Skipped for
    # viewers: reconciliation updates transactions, which viewers cannot do.
    if sie_overlap and total_imported > 0 and not is_viewer:
      try:
        async with session.begin_nested():
          recon_result = await reconciliation.run_unattended_reconciliation_sweep(session, company_id, user_id, date_from=from_date, date_to=to_date)
          await session.execute(
            text("UPDATE bank_connections SET last_sie_sweep = CAST(:s AS jsonb) WHERE id = :id"),
            {"s": json.dumps(reconciliation.to_sweep_summary(recon_result, date_from=from_date, date_to=to_date)), "id": connection["id"]},
          )
        if recon_result.applied > 0 or recon_result.skipped_below_threshold > 0:
          log.info(
            "Post-sync batch reconciliation matched additional transactions",
            {
              "applied": recon_result.applied,
              "skippedBelowThreshold": recon_result.skipped_below_threshold,
              "accounts": [
                {"accountNumber": a.account_number, "applied": a.applied, "skippedBelowThreshold": a.skipped_below_threshold} for a in recon_result.accounts
              ],
            },
          )
      except Exception:
        pass  # Non-critical: transactions remain uncategorized for manual review

    synced_at = _iso(_now_ms())
    await persist_bank_sync_result(
      session,
      {
        "companyId": company_id,
        "connectionId": connection["id"],
        "sessionId": connection.get("session_id"),
        "startedAt": sync_started_at,
        "completedAt": synced_at,
        "accounts": accounts,
      },
    )

    # A bank that refused the requested window answered a narrower one: history_from is the LATEST effective date
    # across the accounts, the date from which every account is complete (#2202).
    narrowed_from = [r["effectiveFromDate"] for r in results if r.get("historyNarrowed") and r.get("effectiveFromDate")]
    history_from = max(narrowed_from) if narrowed_from else None

    return _json(
      {
        "imported": total_imported,
        "duplicates": total_duplicates,
        "last_synced_at": synced_at,
        "requested_from": from_date,
        "history_narrowed": history_from is not None,
        "history_from": history_from,
      }
    )
  except Exception as error:
    return await _sync_failure(ctx, company_id, user_id, connection, log_connection_id, sync_started_at, error)


async def _sync_failure(
  ctx: ExtensionContext, company_id: str, user_id: str, connection: dict[str, Any], log_connection_id: Any, sync_started_at: str, error: Exception
) -> Response:
  session = ctx.session
  log = ctx.log
  # One durable row per failed sync, whichever branch answers. status is the row's state after this handler.
  await emit_bank_sync_failed(
    ctx.emit,
    {
      "connectionId": connection["id"],
      "companyId": company_id,
      "userId": user_id,
      "bankName": connection.get("bank_name"),
      "status": "expired" if isinstance(error, SessionExpiredError) else connection["status"],
      "trigger": "manual",
      "error": error,
    },
  )
  if is_bank_routing_conflict(error):
    # The account selection no longer matches the bound cash account: the 409 carries the picker advice, and the row
    # stores it too so the panel keeps saying it after the toast is gone.
    if is_bank_route_unresolved(error):
      try:
        await persist_bank_route_needs_configuration(session, {"companyId": company_id, "connectionId": connection["id"]})
      except Exception as persist_error:
        log.warn("[enable-banking] Sync: could not store the account selection advice", {"connection_id": connection["id"], "message": str(persist_error)})
    return _error(ctx, error)

  # A bank 429 keeps every path away for hours. The hold covers every connection on the session, across companies
  # (the TS took the service-role client for this one write).
  failed_at = _now_ms()
  cooldown_ms = lease.rate_limit_cooldown_ms(error)
  if cooldown_ms is not None:
    await lease.apply_rate_limit_cooldown(session, connection, error, failed_at)
    # Status, error_message and last_synced_at stay as they are. Never the body in the log.
    log.warn(
      "[enable-banking] Sync: bank rate limit",
      {
        "status": error.status if isinstance(error, AspspUnavailableError) else None,
        "rateLimit": error.rate_limit if isinstance(error, AspspUnavailableError) else None,
        "cooldownMs": cooldown_ms,
        "user_id": user_id,
        "connection_id": log_connection_id,
        "bankName": connection.get("bank_name"),
      },
    )
    return _bank_rate_limited_response(connection["id"], failed_at + cooldown_ms, failed_at)

  # The bank refused a window it has answered before, or every narrower one: not a dead session and not a broken
  # connection, so the row is left alone and the client is told to try again later (#2202).
  if isinstance(error, AspspUnavailableError):
    log.warn(
      "[enable-banking] Sync: bank unavailable, narrowing cannot help",
      {
        "reason": error.reason,
        "dateFrom": error.date_from,
        "status": error.status,
        "body": error.body,
        "user_id": user_id,
        "connection_id": log_connection_id,
        "bankName": connection.get("bank_name"),
      },
    )
    return _json({"error": BANK_UNAVAILABLE_MESSAGE, "code": "BANK_UNAVAILABLE", "retryable": True, "connection_id": connection["id"]}, 503)

  # The connector hop failed (timeout, error envelope, contract mismatch): same treatment.
  if isinstance(error, ConnectorSyncError):
    log.warn(
      "[enable-banking] Sync: connector hop failed",
      {
        "code": error.code,
        "status": error.status,
        "issues": error.issues,
        "bodyLength": len(error.body),
        "user_id": user_id,
        "connection_id": log_connection_id,
        "bankName": connection.get("bank_name"),
      },
    )
    return _json({"error": CONNECTOR_UNAVAILABLE_MESSAGE, "code": "CONNECTOR_UNAVAILABLE", "retryable": True, "connection_id": connection["id"]}, 503)

  log.error(
    "[enable-banking] Sync handler error",
    {
      "message": str(error),
      "name": type(error).__name__,
      "user_id": user_id,
      "connection_id": log_connection_id,
      "connectionStatus": connection["status"],
      "bankName": connection.get("bank_name"),
    },
  )

  # A dead PSD2 session can't be fixed by retrying: flip the connection to 'expired' and tell the client re-auth is
  # required, so it can offer a one-click "Förnya anslutning".
  if isinstance(error, SessionExpiredError):
    await persist_bank_sync_failure(
      session,
      {
        "companyId": company_id,
        "connectionId": connection["id"],
        "sessionId": connection.get("session_id"),
        "startedAt": sync_started_at,
        "status": "expired",
        "message": REAUTH_REQUIRED_MESSAGE,
      },
    )
    return _json({"error": REAUTH_REQUIRED_MESSAGE, "code": "SESSION_EXPIRED", "reauth_required": True, "connection_id": connection["id"]}, 409)

  # Non-session failure: the panel toasts this error verbatim and renders error_message on the card, so both are the
  # short Swedish message. Refresh error_message on rows already in 'error' so a failed retry replaces a stale one.
  if connection["status"] == "error" and not isinstance(error, BankSyncResultObsoleteError):
    await persist_bank_sync_failure(
      session,
      {
        "companyId": company_id,
        "connectionId": connection["id"],
        "sessionId": connection.get("session_id"),
        "startedAt": sync_started_at,
        "status": "error",
        "message": SYNC_FAILED_MESSAGE,
      },
    )
  return _json({"error": SYNC_FAILED_MESSAGE}, 500)


# ── PATCH /accounts ──────────────────────────────────────────────────────────────────────────────────────────────


def _days_from_civil(year: int, month: int, day: int) -> int:
  """Days since 1970-01-01 of a proleptic Gregorian date (day may overflow the month, as V8's Date accepts)."""
  y = year - (1 if month <= 2 else 0)
  era = (y if y >= 0 else y - 399) // 400
  yoe = y - era * 400
  mp = (month + 9) % 12
  doy = (153 * mp + 2) // 5 + day - 1
  doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
  return era * 146097 + doe - 719468


def _lookback_from_ms(value: str) -> float:
  """`new Date(value + 'T00:00:00Z').getTime()` for a YYYY-MM-DD string: NaN for a month outside 1-12 or a day
  outside 1-31 (V8 rolls a day past the month's end over)."""
  year, month, day = (int(p) for p in value.split("-"))
  if not 1 <= month <= 12 or not 1 <= day <= 31:
    return math.nan
  return float(_days_from_civil(year, month, day) * _DAY_MS)


def _initial_lookback_days(raw_lookback: Any, raw_from_date: Any) -> int:
  if isinstance(raw_from_date, str) and _ISO_DAY.search(raw_from_date):
    from_ms = _lookback_from_ms(raw_from_date)
    # Future/invalid dates were already refused; days > 0 is guaranteed.
    days = math.ceil((_now_ms() - from_ms) / _DAY_MS)
    return min(365, max(1, days))
  n = raw_lookback if isinstance(raw_lookback, int | float) and not isinstance(raw_lookback, bool) and math.isfinite(raw_lookback) else 120
  return int(min(365, max(30, js_math_round(float(n)))))


async def update_accounts(request: Request, ctx: ExtensionContext | None) -> Response:
  user_id = _user(ctx)
  if user_id is None or ctx is None:
    return _unauthorized()
  # company_id comes from the verified context, never a fallback to user.id.
  company_id = _company(ctx)
  if company_id is None:
    return _company_required()
  session = ctx.session
  log = ctx.log

  rl = await check_rate_limit(prefix="enable-banking:accounts", identifier=user_id, **RATE_LIMIT_ACCOUNTS)
  if not rl.ok:
    return rl.response  # type: ignore[return-value]

  body = await _read_json_or_null(request)
  connection_id = _prop(body, "connection_id")
  enabled_uids = _prop(body, "enabled_uids")
  raw_lookback = _prop(body, "initial_lookback_days")
  raw_lookback_from_date = _prop(body, "initial_lookback_from_date")
  account_mappings = _prop(body, "account_mappings")

  if not isinstance(connection_id, str) or not connection_id:
    return _json({"error": "connection_id krävs"}, 400)
  if not isinstance(enabled_uids, list) or not all(isinstance(u, str) for u in enabled_uids):
    return _json({"error": "enabled_uids måste vara en lista av strängar"}, 400)
  if len(enabled_uids) == 0:
    return _json({"error": "Välj minst ett konto, eller koppla bort banken om inga konton ska synkas."}, 400)
  if len(enabled_uids) > MAX_ENABLED_UIDS:
    return _json({"error": f"Max {MAX_ENABLED_UIDS} konton per anslutning."}, 400)

  # account_mappings is optional: [{uid, ledger_account}] routing an account's ingest to a specific BAS account (EUR ->
  # 1932). Restricted to BAS class 19 (kassa/bank): a revenue or VAT account here would misroute every bank-side leg.
  mappings: list[dict[str, Any]] = []
  if account_mappings is not UNDEFINED:
    if not isinstance(account_mappings, list):
      return _json({"error": "account_mappings måste vara en lista"}, 400)
    for m in account_mappings:
      if not isinstance(m, dict) or not isinstance(m.get("uid"), str):
        return _json({"error": "account_mappings: varje post kräver uid (sträng)"}, 400)
      ledger = m.get("ledger_account")
      if ledger is not None and (not isinstance(ledger, str) or not _BAS_ACCOUNT_PATTERN.search(ledger)):
        return _json({"error": "account_mappings: ledger_account måste vara ett BAS-konto i klass 19 (1900-1999)"}, 400)
    mappings = account_mappings

  # initial_lookback_days applies only on the pending_selection -> active transition (default 120, clamped to
  # [30, 365]). initial_lookback_from_date (fiscal-year-anchored backfills) wins and must lie in the past.
  if isinstance(raw_lookback_from_date, str) and _ISO_DAY.search(raw_lookback_from_date):
    from_ms = _lookback_from_ms(raw_lookback_from_date)
    if not math.isfinite(from_ms):
      return _json({"error": "initial_lookback_from_date är inte ett giltigt datum."}, 400)
    days_from_date = math.ceil((_now_ms() - from_ms) / _DAY_MS)
    if days_from_date <= 0:
      return _json({"error": "initial_lookback_from_date måste ligga i det förflutna."}, 400)
  initial_lookback_days = _initial_lookback_days(raw_lookback, raw_lookback_from_date)

  try:
    snapshot = await configuration.read_bank_configuration(session, company_id, connection_id)
  except Exception as error:
    return _error(ctx, error)
  connection = snapshot["connection"]

  if connection["status"] not in ("pending_selection", "active"):
    return _json({"error": "Anslutningen kan inte konfigureras i nuvarande status."}, 400)

  existing = _stored_accounts(connection.get("accounts_data"))
  known_uids = {a.get("uid") for a in existing}
  unknown_uids = [uid for uid in enabled_uids if uid not in known_uids]
  if unknown_uids:
    return _json({"error": "Ett eller flera konton kunde inte hittas.", "unknown_uids": unknown_uids}, 400)

  # Without this, a typo'd UID in the mapping list is silently dropped while the response is still 200.
  unknown_mapping_uids = [m["uid"] for m in mappings if m["uid"] not in known_uids]
  if unknown_mapping_uids:
    return _json({"error": "account_mappings innehåller okända konto-uid.", "unknown_uids": unknown_mapping_uids}, 400)

  # A card account that only mirrors the main account is never switched on, whatever the client sent: syncing it adds
  # an opposite-sign twin of every card purchase. It stays off and gets no ledger.
  mirror_card_uids = {a.get("uid") for a in existing if is_mirror_card_account(a)}
  selected_uids = [uid for uid in enabled_uids if uid not in mirror_card_uids]
  if not selected_uids:
    return _json({"error": "Välj minst ett konto, eller koppla bort banken om inga konton ska synkas."}, 400)
  mappings = [m for m in mappings if m["uid"] not in mirror_card_uids]

  # Every requested ledger_account must exist in the company's chart of accounts.
  requested_ledger_accounts = [m["ledger_account"] for m in mappings if isinstance(m.get("ledger_account"), str)]
  if requested_ledger_accounts:
    try:
      async with session.begin_nested():
        chart_rows = (
          await session.execute(
            text("SELECT account_number FROM chart_of_accounts WHERE company_id = :c AND account_number = ANY(:n)"),
            {"c": company_id, "n": requested_ledger_accounts},
          )
        ).all()
    except DBAPIError as chart_read_error:
      return _error(ctx, chart_read_error)
    valid_account_numbers = {r[0] for r in chart_rows}
    invalid = [a for a in requested_ledger_accounts if a not in valid_account_numbers]
    if invalid:
      return _json({"error": "Ett eller flera bokföringskonton finns inte i kontoplanen.", "invalid_accounts": invalid}, 400)

  enabled_set = list(dict.fromkeys(selected_uids))
  enabled_lookup = set(enabled_set)
  mappings_by_uid = {m["uid"]: m for m in mappings}
  updated_accounts: list[dict[str, Any]] = []
  for a in existing:
    mapping = mappings_by_uid.get(a.get("uid"))
    nxt = {**a, "enabled": a.get("uid") in enabled_lookup}
    # Explicit null clears the ledger; an absent mapping leaves it untouched.
    if mapping is not None:
      if mapping.get("ledger_account") is None:
        nxt.pop("ledger_account", None)
      else:
        nxt["ledger_account"] = mapping["ledger_account"]
    # Enabling an account is the deliberate takeover the callback's guard flags exist to force: once made, the flags
    # are stale and would keep rendering a false "synkas i annat bolag" note.
    if nxt["enabled"]:
      for key in ("claimed_by_company_id", "claimed_by_company_name", "deselected_elsewhere"):
        nxt.pop(key, None)
    updated_accounts.append(nxt)

  # Accounts the callback guard left disabled AND unmirrored stay that way through a save that does not enable them.
  never_mirrored_disabled_uids: set[Any] = set()

  try:
    async with session.begin_nested():
      cash_rows = [
        dict(r)
        for r in (
          await session.execute(
            text("SELECT id, external_uid, bank_connection_id, ledger_account, iban, currency, enabled FROM cash_accounts WHERE company_id = :c"),
            {"c": company_id},
          )
        )
        .mappings()
        .all()
      ]
  except DBAPIError as cash_read_error:
    return _error(ctx, cash_read_error)
  for row in cash_rows:
    row["id"] = str(row["id"])
    row["bank_connection_id"] = str(row["bank_connection_id"]) if row["bank_connection_id"] is not None else None

  # Rows that already represent one of THIS connection's accounts, matched on IBAN rather than the provider uid: after
  # a re-authorization (new uids) these are the user's own mappings wearing a stale owner.
  reuse_row_by_uid: dict[Any, dict[str, Any]] = {}
  own_iban_row_ids: set[str] = set()
  for a in updated_accounts:
    normalized = normalize_iban(a.get("iban"))
    matches = [r for r in cash_rows if normalize_iban(r["iban"]) == normalized and r["currency"] == a.get("currency")] if normalized else []
    for match in matches:
      own_iban_row_ids.add(match["id"])
    reuse_row: dict[str, Any] | None = next((r for r in matches if r["ledger_account"] == a.get("ledger_account")), None) or (matches[0] if matches else None)
    if reuse_row is not None:
      reuse_row_by_uid[a.get("uid")] = reuse_row
  existing_ledger_by_uid = {r["external_uid"]: r["ledger_account"] for r in cash_rows if r["bank_connection_id"] == connection["id"] and r["external_uid"]}

  # Slots held by OTHER connections' PSD2 accounts. Manual rows are not foreign (promotion adopts them), nor are rows
  # held by a REVOKED connection (orphaned leftovers), nor rows unchecked in their connection's picker (no live
  # claim), nor rows with one of this connection's IBANs (the same physical account under a stale owner).
  foreign_connection_ids = list(
    dict.fromkeys(r["bank_connection_id"] for r in cash_rows if r["bank_connection_id"] is not None and r["bank_connection_id"] != connection["id"])
  )
  revoked_connection_ids = await cash_accounts_service.get_revoked_connection_ids(session, company_id, foreign_connection_ids)
  foreign_connected_ledgers = {
    r["ledger_account"]
    for r in cash_rows
    if r["bank_connection_id"] is not None
    and r["bank_connection_id"] != connection["id"]
    and r["bank_connection_id"] not in revoked_connection_ids
    and r["enabled"] is not False
    and r["id"] not in own_iban_row_ids
  }

  effective_ledger_by_uid: dict[Any, str] = {}
  used_ledgers: set[str] = set()
  duplicate_ledgers: list[str] = []
  conflicting_ledgers: list[str] = []

  # First pass: CHECKED accounts with an explicit or previously mirrored ledger: the hard claims.
  for a in updated_accounts:
    if a.get("uid") not in enabled_lookup:
      continue
    ledger = a.get("ledger_account") if a.get("ledger_account") is not None else existing_ledger_by_uid.get(a.get("uid"))
    if not ledger:
      continue
    if ledger in used_ledgers and ledger not in duplicate_ledgers:
      duplicate_ledgers.append(ledger)
    if ledger in foreign_connected_ledgers and existing_ledger_by_uid.get(a.get("uid")) != ledger and ledger not in conflicting_ledgers:
      conflicting_ledgers.append(ledger)
    used_ledgers.add(ledger)
    effective_ledger_by_uid[a.get("uid")] = ledger

  # UNCHECKED accounts hold their ledger only as a soft claim: theirs unless a checked account wants it.
  yielded_uids: set[Any] = set()
  for a in updated_accounts:
    if a.get("uid") in enabled_lookup:
      continue
    ledger = a.get("ledger_account")
    if ledger is None:
      ledger = existing_ledger_by_uid.get(a.get("uid"))
    if ledger is None:
      reuse = reuse_row_by_uid.get(a.get("uid"))
      ledger = reuse["ledger_account"] if reuse else None
    if not ledger:
      never_mirrored_disabled_uids.add(a.get("uid"))
      continue
    contested = ledger in used_ledgers or (ledger in foreign_connected_ledgers and existing_ledger_by_uid.get(a.get("uid")) != ledger)
    if contested:
      yielded_uids.add(a.get("uid"))
      continue
    used_ledgers.add(ledger)
    effective_ledger_by_uid[a.get("uid")] = ledger

  if duplicate_ledgers:
    return _json({"error": "Flera bankkonton kan inte bokföras på samma konto. Välj olika bokföringskonton.", "duplicate_accounts": duplicate_ledgers}, 400)
  if conflicting_ledgers:
    return _json({"error": "Bokföringskontot används redan av ett bankkonto från en annan bankanslutning.", "conflicting_accounts": conflicting_ledgers}, 400)

  # Second pass: allocate a free slot for CHECKED accounts with no ledger at all. Preparation only: a failure aborts
  # before any configuration or chart write.
  for a in updated_accounts:
    if a.get("uid") not in enabled_lookup or a.get("uid") in effective_ledger_by_uid:
      continue
    try:
      resolved = await cash_accounts_service.resolve_psd2_ledger_account(
        session,
        company_id,
        user_id,
        {"iban": a.get("iban"), "currency": a.get("currency"), "accountName": a.get("name"), "exclude": used_ledgers, "prepareOnly": True},
      )
    except Exception as alloc_error:
      return _error(ctx, alloc_error)
    allocated = resolved.get("ledgerAccount") if resolved else None
    if resolved and resolved.get("reuseCashAccountId"):
      reuse_row_by_uid[a.get("uid")] = {"id": resolved["reuseCashAccountId"], "ledger_account": resolved["ledgerAccount"]}
    if not allocated:
      return _error(ctx, {"code": "CONFLICT"})
    used_ledgers.add(allocated)
    effective_ledger_by_uid[a.get("uid")] = allocated

  # accounts_data mirrors the resolved assignment so the picker pre-fills reality on the next open.
  for a in updated_accounts:
    if a.get("uid") in never_mirrored_disabled_uids:
      continue
    if a.get("uid") in yielded_uids:
      a.pop("ledger_account", None)
      continue
    ledger = effective_ledger_by_uid.get(a.get("uid"))
    if ledger is None:
      a.pop("ledger_account", None)
    else:
      a["ledger_account"] = ledger

  # Release, chart creation, account promotion and routing commit together; the save refuses when the configuration
  # snapshot changed.
  selections: list[dict[str, Any]] = []
  for account in updated_accounts:
    reuse = reuse_row_by_uid.get(account.get("uid"))
    selection: dict[str, Any] = {"uid": account.get("uid"), "enabled": account.get("enabled") is not False, "currency": account.get("currency")}
    if account.get("ledger_account") is not None:
      selection["ledger_account"] = account["ledger_account"]
    selection["reuse_cash_account_id"] = reuse["id"] if reuse and reuse["ledger_account"] == account.get("ledger_account") else None
    selections.append(selection)
  try:
    saved = await configuration.save_bank_account_selection(session, company_id, user_id, connection["id"], snapshot["token"], selections)
  except Exception as error:
    return _error(ctx, error)
  await session.commit()
  updated_accounts = [dict(a) for a in saved["accounts"]]
  new_status = saved["status"]
  log.info(
    "[enable-banking] Account selection saved",
    {
      "connectionId": connection["id"],
      "enabledCount": len(enabled_set),
      "totalCount": len(existing),
      "previousStatus": connection["status"],
      "newStatus": new_status,
      # Unused rows of unchecked accounts deleted when they gave their ledger up.
      "yieldedCashAccounts": saved.get("yielded") or [],
      "userId": user_id,
      "companyId": company_id,
    },
  )

  try:
    await ctx.emit(
      event(
        BankConnectionAccountSelectionChanged(
          connection_id=connection["id"],
          bank_name=connection.get("bank_name"),
          previous_status=connection["status"],
          new_status=new_status,
          enabled_count=len(enabled_set),
          total_count=len(existing),
          user_id=user_id,
          company_id=company_id,
        )
      )
    )
  except Exception as emit_error:
    log.error(  # noqa: TRY400 - the TS log.error
      "[enable-banking] Failed to emit account selection event",
      {"errorMessage": str(emit_error), "connectionId": connection["id"], "userId": user_id, "companyId": company_id},
    )

  initial_sync_summary: dict[str, Any] | None = None
  initial_sync_error: str | None = None

  # One writer per first import: the backfill claims the shared lease like the cron and the agent-triggered sync. The
  # claim is never released (its 15-minute window covers a backfill that outlives the response). When another sync
  # holds the lease, or the claim errors, the backfill is left to the cron, answered as deferred.
  initial_sync_leased = False
  if connection["status"] == "pending_selection":
    try:
      async with session.begin_nested():
        initial_sync_leased = await lease.claim_sync_lease(session, connection["id"], _now_ms())
      await session.commit()
    except Exception as lease_error:
      log.warn("[enable-banking] Could not claim the sync lease for the initial backfill", {"connectionId": connection["id"], "message": str(lease_error)})
    if not initial_sync_leased:
      initial_sync_error = INITIAL_SYNC_DEFERRED
      log.info(
        "[enable-banking] Inline initial backfill skipped: sync lease not taken, cron will run it",
        {"connectionId": connection["id"], "userId": user_id, "companyId": company_id},
      )

  if initial_sync_leased:
    try:
      initial_sync_summary = await _initial_backfill(ctx, company_id, user_id, connection, updated_accounts, initial_lookback_days)
    except Exception as sync_error:
      initial_sync_error = str(sync_error)
    if initial_sync_error is not None:
      log.error(
        "[enable-banking] Inline initial backfill failed: cron will retry",
        {"connectionId": connection["id"], "error": initial_sync_error, "userId": user_id, "companyId": company_id},
      )

  response: dict[str, Any] = {"success": True, "enabled_count": len(enabled_set), "total_count": len(existing)}
  if initial_sync_summary:
    response["initial_sync"] = initial_sync_summary
  if initial_sync_error:
    response["initial_sync_error"] = initial_sync_error
  return _json(response)


def _job_queue() -> Any:
  """The request's JobQueueManager, flushed after the response; None outside one (a script)."""
  from api.worker import JobQueueManager

  try:
    return JobQueueManager.get()
  except (RuntimeError, LookupError):
    return None


async def _recover_after_cancel(session: AsyncSession) -> None:
  """Leave the request session usable after the race cancelled the syncs. Cancelled between statements (bank I/O),
  each account's savepoint has already rolled its writes back and the connection is fine: nothing to do. Cancelled
  inside a statement, the connection is invalidated and only a full rollback recovers the session; everything before
  the backfill (the selection save, the lease claim) is committed already, so only the cancelled syncs' writes go.
  A rollback expires every instance in the session, and the dispatcher still reads the authenticated user after the
  handler returns, so the instances are detached first, keeping what they loaded."""
  try:
    async with session.begin_nested():
      await session.execute(text("SELECT 1"))
  except (SQLAlchemyError, OSError):
    session.expunge_all()
    await session.rollback()


async def _continue_backfill_in_worker(
  ctx: ExtensionContext,
  company_id: str,
  user_id: str,
  connection_id: str,
  accounts: list[dict[str, Any]],
  from_date: str,
  to_date: str,
  options: dict[str, Any],
) -> None:
  """The 60 s race was lost. The TS's syncPromise kept running past the response and its imports landed; the sweep and
  persistBankSyncResult never ran, so the cron still backfilled the connection (initial_sync_completed_at IS NULL)
  once the lease expired. Here the cancelled syncs are undone and the same syncs run again as a worker job on its own
  session (api.open_banking.jobs), which commits their imports and, like the TS, persists nothing."""
  await _recover_after_cancel(ctx.session)
  queue = _job_queue()
  if queue is None:
    ctx.log.warn("[enable-banking] Inline initial backfill timed out outside a request: left to the cron", {"connectionId": connection_id})
    return
  queue.enqueue_job(CONTINUE_INITIAL_BACKFILL_ACTOR, company_id, user_id, connection_id, accounts, from_date, to_date, options)


async def _initial_backfill(
  ctx: ExtensionContext, company_id: str, user_id: str, connection: dict[str, Any], updated_accounts: list[dict[str, Any]], initial_lookback_days: int
) -> dict[str, Any]:
  """The inline initial backfill on activation, so the user has data the moment account selection is done."""
  session = ctx.session
  log = ctx.log
  accounts_to_sync = [a for a in updated_accounts if a.get("enabled") is not False]
  to_date = _iso_day(_now_ms())
  from_date = _iso_day(_now_ms() - initial_lookback_days * _DAY_MS)

  # The same guard the manual /sync and the cron apply. This path also runs on RENEWAL, and a fresh consent often makes
  # the bank release history over an already-bookkept period: without the guard those rows would be auto-categorized
  # into new verifikat (double-booking) instead of linked to the ones that describe them.
  sie_overlap = await _sie_overlap(session, company_id, from_date)
  is_viewer = await _is_viewer(session, company_id, user_id)

  log.info(
    "[enable-banking] Starting inline initial backfill",
    {
      "connectionId": connection["id"],
      "accountCount": len(accounts_to_sync),
      "lookbackDays": initial_lookback_days,
      "fromDate": from_date,
      "toDate": to_date,
      "sieOverlap": bool(sie_overlap),
    },
  )

  initial_sync_started_at = _iso(_now_ms())
  ingest_fn = ctx.services.ingest_transactions if ctx.services is not None else None
  options: dict[str, Any] = {
    "strategy": "longest",
    **({"skipAutoCategorization": True} if sie_overlap else {}),
    **({"rawInsertOnly": True} if is_viewer else {}),
  }
  # The 60 s race bounds the account syncs only, as Promise.race([syncPromise, timeoutPromise]) did: the reads above
  # and the sweep and persist below run outside it.
  try:
    results = await asyncio.wait_for(
      sync_all_accounts(session, company_id, user_id, connection["id"], accounts_to_sync, from_date, to_date, ingest_fn, options), INITIAL_SYNC_TIMEOUT_S
    )
  except TimeoutError:
    await _continue_backfill_in_worker(ctx, company_id, user_id, connection["id"], accounts_to_sync, from_date, to_date, options)
    raise RuntimeError(INITIAL_SYNC_TIMEOUT) from None

  total_imported = sum(r["imported"] for r in results)
  total_duplicates = sum(r["duplicates"] for r in results)
  min_dates = [r["returnedMinBookingDate"] for r in results if r.get("returnedMinBookingDate")]
  max_dates = [r["returnedMaxBookingDate"] for r in results if r.get("returnedMaxBookingDate")]
  returned_min = min(min_dates) if min_dates else None
  returned_max = max(max_dates) if max_dates else None

  # Post-backfill reconciliation sweep: link just-imported rows to the verifikat that already describe them. One run
  # per enabled ledger account with a resolved cash-account scope (the pooled form can cross-link accounts,
  # #1290/#1298); an unresolved scope skips that account instead of widening. The window opens at the OLDEST booking
  # date the bank returned when that is older than the requested from date. The sweep writes bank-feed metadata only.
  sweep_date_from = returned_min if returned_min and returned_min < from_date else from_date
  total_auto_matched = 0
  if sie_overlap and total_imported > 0 and not is_viewer:
    ledger_accounts = list(dict.fromkeys(a["ledger_account"] for a in accounts_to_sync if isinstance(a.get("ledger_account"), str) and a["ledger_account"]))
    for ledger_account in ledger_accounts:
      try:
        async with session.begin_nested():
          scope = await reconciliation.resolve_cash_account_scope(session, company_id, ledger_account)
          if not scope.found:
            log.warn(
              "[enable-banking] No cash_accounts row for ledger account; skipping its reconciliation sweep",
              {"connectionId": connection["id"], "ledgerAccount": ledger_account},
            )
            continue
          recon_result = await reconciliation.run_reconciliation(
            session,
            company_id,
            user_id,
            date_from=sweep_date_from,
            date_to=to_date,
            account_number=scope.account_number,
            currency=scope.currency,
            cash_account_id=scope.cash_account_id,
            include_unassigned=scope.include_unassigned,
            # Unattended: never commit low-confidence matches, but keep the 0.75-0.89 band for "Granska förslag".
            confidence_threshold=reconciliation.DEFAULT_UNATTENDED_CONFIDENCE_THRESHOLD,
            persist_suggestions=True,
          )
        total_auto_matched += recon_result.applied
        if recon_result.applied > 0 or recon_result.skipped_below_threshold > 0:
          log.info(
            "[enable-banking] Post-backfill reconciliation linked imported rows to existing verifikat",
            {
              "connectionId": connection["id"],
              "accountNumber": scope.account_number,
              "applied": recon_result.applied,
              "skippedBelowThreshold": recon_result.skipped_below_threshold,
              "total": len(recon_result.matches),
            },
          )
      except Exception:
        pass  # Non-critical: rows stay unmatched for manual review.

  await persist_bank_sync_result(
    session,
    {
      "companyId": company_id,
      "connectionId": connection["id"],
      "sessionId": connection.get("session_id"),
      "startedAt": initial_sync_started_at,
      "completedAt": _iso(_now_ms()),
      "accounts": accounts_to_sync,
      "initialSync": {"requestedFrom": from_date, "returnedMin": returned_min, "returnedMax": returned_max, "lookbackDays": initial_lookback_days},
    },
  )
  summary = {
    "imported": total_imported,
    "duplicates": total_duplicates,
    "auto_matched": total_auto_matched,
    "requested_from": from_date,
    "returned_min_date": returned_min,
    "returned_max_date": returned_max,
  }
  log.info("[enable-banking] Inline initial backfill complete", {"connectionId": connection["id"], **summary})
  return summary


# ── DELETE /disconnect ───────────────────────────────────────────────────────────────────────────────────────────


async def disconnect(request: Request, ctx: ExtensionContext | None) -> Response:
  user_id = _user(ctx)
  if user_id is None or ctx is None:
    return _unauthorized()
  company_id = _company(ctx)
  if company_id is None:
    return _company_required()

  rl = await check_rate_limit(prefix="enable-banking:disconnect", identifier=user_id, **RATE_LIMIT_DISCONNECT)
  if not rl.ok:
    return rl.response  # type: ignore[return-value]

  parsed = safe_parse(_ConnectionBody, await _read_json_or_null(request))
  if not parsed.success:
    return _error(ctx, parsed.error)

  try:
    await retire_connection.retire_bank_connection(ctx.session, company_id, user_id, parsed.data.connection_id, ctx.log, ctx.emit)
  except Exception as error:
    return _error(ctx, error)
  return _json({"success": True})


# ── The integration ─────────────────────────────────────────────────────────────────────────────────────────────


enable_banking_extension = Extension(
  id="enable-banking",
  name="Enable Banking (PSD2)",
  version="1.0.0",
  settings_panel=SettingsPanelDefinition(label="Bankintegration (PSD2)", path="/settings/banking"),
  # Registry-resolved services for core callers (contract: lib/bank-sync/trigger-sync-contract.ts). The agent-triggered
  # sync behind POST /v1/companies/{id}/bank-connections/{connectionId}/sync and the MCP tool.
  services={"triggerConnectionSync": trigger_connection_sync},
  api_routes=[
    ApiRouteDefinition(method="GET", path="/banks", handler=list_banks),
    ApiRouteDefinition(method="GET", path="/reusable-sessions", handler=list_reusable_sessions),
    ApiRouteDefinition(method="POST", path="/attach", handler=attach_session),
    ApiRouteDefinition(method="POST", path="/connect", handler=connect_bank),
    # A viewer syncs too, on purpose: the handler gives it rawInsertOnly, so its rows land uncategorised and nothing
    # is booked.
    ApiRouteDefinition(method="POST", path="/sync", handler=sync_connection, viewer_may=True),
    ApiRouteDefinition(method="PATCH", path="/accounts", handler=update_accounts),
    ApiRouteDefinition(method="DELETE", path="/disconnect", handler=disconnect),
  ],
  event_handlers=[],
)
