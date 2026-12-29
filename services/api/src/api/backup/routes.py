"""The cloud backup's routes (port of src/extensions/general/cloud-backup/index.ts): connect, the OAuth callbacks,
disconnect, status, schedule and "Synka nu", each for the provider `?provider=` names.

Accounted's callbacks were same-origin routes that read the session cookie. Here, as at the other integrations' callbacks,
the provider redirects to the web app's page of the same path, which calls the route with `Accept: application/json` and
follows the `{redirect}` it answers."""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final
from urllib.parse import urlencode
from uuid import UUID

import structlog
from sqlalchemy import text
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from api.auth.callback_origin import resolve_callback_origin
from api.backup import run_claim, sync
from api.backup.cloud_provider import CloudScopeMissingError, CloudStorageProvider
from api.backup.crypto import OAuthState, create_oauth_state, decrypt_token, encrypt_token, verify_oauth_state
from api.backup.google_provider import google_drive_provider
from api.backup.providers import CLOUD_PROVIDERS, provider_from_request
from api.backup.run_claim import ScheduleKey
from api.backup.schedule import is_valid_hour, iso, stockholm_hour_to_utc_hour
from api.backup.types import CloudBackupStatus, CloudConnection, CloudProviderStatus, CloudSchedule
from api.common.errors import error_response_from_code
from api.integrations.types import ExtensionContext
from api.migration_providers.connect_routes import request_origin, resolve_oauth_origin
from api.worker import enqueue_job

response_log = structlog.get_logger("cloud-backup")

ROOT: Final = "/extensions/ext/cloud-backup"
COMPLETE_PATH: Final = "/oauth/complete"
_PAGE_HEADERS: Final = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
_DEFAULT_SCHEDULE: Final[CloudSchedule] = {
  "enabled": False,
  "hour_utc": 3,
  "hour_local": 5,
  "last_auto_sync_at": None,
  "last_auto_sync_status": None,
  "last_auto_sync_error": None,
}

type _Handler = Callable[[Request, ExtensionContext, CloudStorageProvider], Awaitable[Response]]


def _error(message: str, status: int = 500) -> Response:
  return JSONResponse({"error": message}, status)


def _for_provider(handler: _Handler) -> Callable[[Request, Any], Awaitable[Response]]:
  """An unknown provider is refused, never a fallback: a company's backup must not go to another destination over a typo.
  Only /connect also needs the deployment's credentials; a person can always disconnect or switch a schedule off."""

  async def route(request: Request, ctx: ExtensionContext) -> Response:
    provider = provider_from_request(request)
    return _error("unknown_provider", 400) if provider is None else await handler(request, ctx, provider)

  return route


def _redirect(request: Request, url: str) -> Response:
  if "application/json" in request.headers.get("accept", "").lower():
    return JSONResponse({"redirect": url}, headers=_PAGE_HEADERS)
  return RedirectResponse(url, 307)


def _callback_origin(request: Request) -> str:
  return resolve_callback_origin(request_origin(request))


# ── Connecting ───────────────────────────────────────────────────────────────────────────────────────────────────


@_for_provider
async def connect(request: Request, ctx: ExtensionContext, provider: CloudStorageProvider) -> Response:
  """POST /connect: the provider's consent URL."""
  if not provider.is_configured():
    return _error("provider_not_configured", 400)
  try:
    state = create_oauth_state(ctx.user_id, ctx.company_id, await resolve_oauth_origin(request, ctx.session))
    return JSONResponse({"url": provider.build_authorization_url(_callback_origin(request), state)})
  except Exception as err:
    ctx.log.error("connect failed", err)  # noqa: TRY400 - the extension's logger
    return _error(str(err))


def callback_hop(provider: CloudStorageProvider) -> Callable[[Request, Any], Awaitable[Response]]:
  """GET <callback path>, the redirect URI registered with the provider, always on the app's host. Someone who started on a
  brand domain has no session there, so this only forwards the answer, without auth, to the origin sealed in the state,
  where /oauth/complete finishes with the person's own session. A state that does not verify goes to the app."""

  async def hop(request: Request, _ctx: Any = None) -> Response:
    given = request.query_params
    verified = verify_oauth_state(given["state"]) if given.get("state") else None
    params = {key: given[key] for key in ("code", "state", "error") if given.get(key)}
    origin = (verified and verified.origin) or _callback_origin(request)
    return _redirect(request, f"{origin}{ROOT}{COMPLETE_PATH}?{urlencode({**params, 'provider': provider.id})}")

  return hop


@_for_provider
async def complete(request: Request, ctx: ExtensionContext, provider: CloudStorageProvider) -> Response:
  """GET /oauth/complete: store the connection, start the first backup, and land on the settings page the flow started on."""
  given = request.query_params
  verified = verify_oauth_state(given["state"]) if given.get("state") else None
  origin = _callback_origin(request)

  def land(status: str, reason: str | None = None) -> Response:
    params = {"cloud_backup": status, "provider": provider.id, **({"reason": reason} if reason else {})}
    return _redirect(request, f"{(verified and verified.origin) or origin}/settings/backup?{urlencode(params)}")

  if refusal := _refusal(request, ctx, verified):
    return land("error", refusal)
  try:
    # The exchange repeats the redirect_uri of the consent request.
    grant = await provider.exchange_code(origin, given["code"])
    connection: CloudConnection = {
      "refresh_token_encrypted": encrypt_token(grant.refresh_token),
      "account_email": grant.account_label,
      "connected_at": iso(datetime.now(UTC)),
      "root_folder_id": None,
      "company_folder_id": None,
      "company_folder_path": None,
    }
    await ctx.settings.set(provider.keys.connection, connection)
    # On from the first connect: a backup that defaults to off protects nobody. A reconnect keeps the person's schedule.
    first = not await ctx.settings.get(provider.keys.schedule)
    if first:
      await ctx.settings.set(provider.keys.schedule, {**_DEFAULT_SCHEDULE, "enabled": True})
    # Next's `after()` is an actor here.
    enqueue_job("backup.first_sync", ctx.user_id, ctx.company_id, provider.id, origin)
    return land("connected_first" if first else "connected")
  except CloudScopeMissingError:
    # The person left the storage box unticked: their choice, not our failure, and nothing was stored.
    ctx.log.info(f"{provider.id} grant refused: storage scope not granted")
    return land("error", "missing_scope")
  except Exception as err:
    ctx.log.error(f"{provider.id} oauth callback failed", err)  # noqa: TRY400 - the extension's logger
    return land("error", str(err)[:80])


def _refusal(request: Request, ctx: ExtensionContext, state: OAuthState | None) -> str | None:
  given = request.query_params
  if given.get("error"):
    return given["error"]
  if not given.get("code") or not given.get("state"):
    return "missing_params"
  if state is None:
    return "invalid_state"
  return None if (state.user_id, state.company_id) == (ctx.user_id, ctx.company_id) else "state_mismatch"


# ── Disconnecting ────────────────────────────────────────────────────────────────────────────────────────────────


async def _grant_shared_with_other_company(ctx: ExtensionContext, provider: CloudStorageProvider, connection: CloudConnection) -> bool:
  """Whether another company is connected to the same account. Google ends the account's whole grant when one token is
  revoked, so a revoke would silently stop the backups of a byrå's other clients on that account. Unknown counts as
  shared: a grant left standing is harmless."""
  if not connection.get("account_email"):
    return True
  async with ctx.session.begin_nested():
    return bool(
      await ctx.session.scalar(
        text(
          """SELECT EXISTS (SELECT 1 FROM extension_data WHERE extension_id = 'cloud-backup' AND key = :key
          AND value->>'account_email' = :email AND company_id <> CAST(:company AS uuid))"""
        ),
        {"key": provider.keys.connection, "email": connection["account_email"], "company": ctx.company_id},
      )
    )


@_for_provider
async def disconnect(request: Request, ctx: ExtensionContext, provider: CloudStorageProvider) -> Response:
  """POST /disconnect: revoke the grant and clear this provider's connection, last sync and schedule."""
  try:
    connection: CloudConnection | None = await ctx.settings.get(provider.keys.connection)
    if connection:
      try:
        if await _grant_shared_with_other_company(ctx, provider, connection):
          ctx.log.info(f"{provider.id} grant shared with another company; not revoked")
        else:
          await provider.revoke(decrypt_token(connection["refresh_token_encrypted"]), _callback_origin(request))
      except Exception as err:
        ctx.log.warn("token revoke failed (continuing)", err)
    for key in (provider.keys.connection, provider.keys.last_sync, provider.keys.schedule):
      await ctx.settings.clear(key)
    return JSONResponse({"ok": True})
  except Exception as err:
    ctx.log.error("disconnect failed", err)  # noqa: TRY400 - the extension's logger
    return _error(str(err))


# ── Status and schedule ──────────────────────────────────────────────────────────────────────────────────────────


async def _provider_status(ctx: ExtensionContext, provider: CloudStorageProvider) -> CloudProviderStatus:
  connection: CloudConnection | None = await ctx.settings.get(provider.keys.connection)
  stored: CloudConnection | dict[str, Any] = connection or {}
  needs_reauth = stored.get("status") == "needs_reauth"
  return {
    "provider": provider.id,
    "configured": provider.is_configured(),
    "connected": bool(connection),
    "needs_reauth": needs_reauth,
    "reauth_reason": (stored.get("needs_reauth_reason") or "token_revoked") if needs_reauth else None,
    "account_email": stored.get("account_email"),
    "connected_at": stored.get("connected_at"),
    "last_sync": await ctx.settings.get(provider.keys.last_sync),
    "schedule": await ctx.settings.get(provider.keys.schedule),
  }


async def status(_request: Request, ctx: Any) -> Response:
  """GET /status: every provider's connection, last sync and schedule."""
  providers = [await _provider_status(ctx, provider) for provider in CLOUD_PROVIDERS]
  google = next(own for own in providers if own["provider"] == google_drive_provider.id)
  answer: CloudBackupStatus = {
    "providers": providers,
    "connected": google["connected"],
    "needs_reauth": google["needs_reauth"],
    "account_email": google["account_email"],
    "connected_at": google["connected_at"],
    "last_sync": google["last_sync"],
    "schedule": google["schedule"],
  }
  return JSONResponse({"data": answer})


@dataclass(frozen=True, slots=True)
class _ScheduleEdit:
  """What a person sets. The rest of the record is the runs': the claim, the outcome, the failure count, the last mail."""

  enabled: bool
  hour_utc: int
  hour_local: int | None

  def on(self, current: CloudSchedule | None) -> CloudSchedule:
    stored: Any = {**(current or {})}
    edited = {**stored, "enabled": self.enabled, "hour_utc": self.hour_utc}
    if self.enabled and not stored.get("enabled"):
      # The page's warning about a stale backup counts from here.
      edited["enabled_at"] = iso(datetime.now(UTC))
    # hour_local wins over hour_utc, so an old one must not outlive an edit that names only the UTC hour.
    edited.pop("hour_local", None)
    if self.hour_local is not None:
      edited["hour_local"] = self.hour_local
    return {**dict.fromkeys(("last_auto_sync_at", "last_auto_sync_status", "last_auto_sync_error")), **edited}


def _schedule_edit(body: Any) -> _ScheduleEdit | str:
  """The edit, or what is wrong with it. `hour_utc` alone is an old client's."""
  if not isinstance(body.get("enabled"), bool):
    return "enabled must be a boolean"
  if is_valid_hour(body.get("hour_local")):
    hour = int(body["hour_local"])
    return _ScheduleEdit(body["enabled"], stockholm_hour_to_utc_hour(hour), hour)
  if is_valid_hour(body.get("hour_utc")):
    return _ScheduleEdit(body["enabled"], int(body["hour_utc"]), None)
  return "hour_local must be an integer between 0 and 23"


@_for_provider
async def schedule(request: Request, ctx: ExtensionContext, provider: CloudStorageProvider) -> Response:
  """PUT /schedule: the provider's nightly backup on or off, and its hour. Written at the version read, and again on the
  record as it is when a run wrote in between: a plain write would bring back a claim its run had released, or erase one a
  run still holds. The member who saves becomes the record's owner, whom the backup runs as and the failure mail goes to."""
  try:
    edit = _schedule_edit(await request.json())
    if isinstance(edit, str):
      return _error(edit, 400)
    key = ScheduleKey(UUID(ctx.company_id), provider.keys.schedule)
    row = await run_claim.read_schedule_row(ctx.session, key)
    if row is None:
      # No record, so no run to race with.
      created = edit.on(None)
      await ctx.settings.set(key.schedule_key, created)
      return JSONResponse({"data": created})
    saved: list[CloudSchedule] = []

    def patch(current: CloudSchedule) -> CloudSchedule:
      saved.append(edit.on(current))
      return saved[-1]

    outcome = await run_claim.patch_schedule_row(ctx.session, key, row, patch, user_id=UUID(ctx.user_id))
    if outcome != "written":
      # Disconnected meanwhile, or written over on every try.
      return error_response_from_code("CONFLICT", response_log, reason=f"schedule edit for {provider.id} not saved: {outcome}")
    return JSONResponse({"data": saved[-1]})
  except Exception as err:
    ctx.log.error("update schedule failed", err)  # noqa: TRY400 - the extension's logger
    return _error(str(err), 400)


# ── Synka nu ─────────────────────────────────────────────────────────────────────────────────────────────────────


async def _sync_options(request: Request) -> dict[str, Any]:
  try:
    body = await request.json()
  except (json.JSONDecodeError, UnicodeDecodeError):
    return {}
  return body if isinstance(body, dict) else {}


@_for_provider
async def sync_now(request: Request, ctx: ExtensionContext, provider: CloudStorageProvider) -> Response:
  """POST /sync: back up to the provider now, unless a run is already at it (api.backup.run_claim)."""
  try:
    options = await _sync_options(request)
    company, user = UUID(ctx.company_id), UUID(ctx.user_id)

    async def back_up() -> sync.SyncDone | sync.SyncFailed:
      return await sync.perform_sync(
        ctx.session,
        company_id=company,
        user_id=user,
        origin=_callback_origin(request),
        provider=provider,
        include_documents=options.get("include_documents") is not False,
        allow_document_fallback=options.get("allow_document_fallback") is True,
      )

    result = await run_claim.with_manual_run_claim(ctx.session, ScheduleKey(company, provider.keys.schedule), back_up)
  except Exception as err:
    ctx.log.error("sync failed", err)  # noqa: TRY400 - the extension's logger
    return _error(str(err))
  if result is None:
    return _error("sync_in_progress", 409)
  if isinstance(result, sync.SyncFailed):
    return _sync_failed(result)
  summary = {"web_view_link": result.web_view_link, "uploaded_count": result.uploaded_count, "skipped_count": result.skipped_count}
  return JSONResponse({"data": {**result.last_sync, **summary}})


def _sync_failed(result: sync.SyncFailed) -> Response:
  match result.reason:
    case "not_connected":
      return _error("not_connected", 400)
    case "needs_reauth":
      return JSONResponse({"error": "needs_reauth", "reauth_reason": result.reauth_reason}, 400)
    case "archive_too_large":
      return JSONResponse({"error": "archive_too_large", "size_bytes": result.size_bytes, "size_limit_bytes": result.size_limit_bytes}, 413)
  return _error(result.message)
