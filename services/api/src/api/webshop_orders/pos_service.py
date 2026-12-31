"""The POS sales capability as service functions, shared by the dashboard's routes and the operations (v1 REST, MCP, staged
approvals), so the doors cannot drift apart (port of src/lib/pos-sales/service.ts).

Every function answers as pos_book_day.book_pos_sales_day does: `{ok: True, data[, created][, warnings]}`,
`{ok: True, dryRun: True, preview}` or `{ok: False, code[, details][, error]}`.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_reference import is_standard_bas_account
from api.accounts.ops import attempt, db_message, sqlstate
from api.common.dates import add_days_iso, today_iso_stockholm
from api.common.invariants.iso_date import is_sane_date_string
from api.common.js_json import js_stringify
from api.common.zod import safe_parse
from api.companies.org_number import company_org_number
from api.events.bus import event_bus
from api.events.types import PosConnected, event
from api.logging import Logger
from api.onboarding import service as onboarding_service
from api.webshop_orders import pos_connect_client, pos_sync
from api.webshop_orders.pos_book_day import DAY_COLUMNS, load_day_and_connection, pos_row
from api.webshop_orders.pos_connect_client import POS_CONNECT_UNCONFIGURED, PosConnectDeps, PosConnectError
from api.webshop_orders.pos_evaluate import PosDayEvaluation, build_pos_day_entry, evaluate_pos_day, json_number, pos_day_description
from api.webshop_orders.pos_settings import PosSalesSettings, PosSalesSettingsPatchSchema, apply_pos_sales_settings_patch, resolve_pos_sales_settings
from api.webshop_orders.pos_types import normalize_day_summary

type Outcome = dict[str, Any]

connect_deps = PosConnectDeps()
"""Test seam for the Connect transport."""

# Never the handle: members do not read it.
_CONNECTION_COLUMNS = """id, company_id, provider, provider_name, route, venue_ref, venue_name, status, health, health_code, sync_from,
  synced_through, next_run_at, lease_until, last_success_at, last_error_code, last_error_at, failures_in_row, settings, created_by,
  created_at, ended_by, ended_at, updated_at"""

_SUMMARY_COLUMNS = DAY_COLUMNS.removesuffix(", day")


def _done(data: Any, **extra: Any) -> Outcome:
  return {"ok": True, **extra, "data": data}


def _preview(**preview: Any) -> Outcome:
  return {"ok": True, "dryRun": True, "preview": preview}


def _refused(code: str, **details: Any) -> Outcome:
  return {"ok": False, "code": code, **({"details": details} if details else {})}


def _connect_failure(err: PosConnectError) -> Outcome:
  code = POS_CONNECT_UNCONFIGURED if err.code == POS_CONNECT_UNCONFIGURED else "POS_CONNECT_FAILED"
  return _refused(code, connect_code=err.code, retryable=err.retryable)


def _view(connection: Mapping[str, Any]) -> dict[str, Any]:
  """The connection with the stored settings merged over the defaults."""
  row = pos_row(connection)
  return {**row, "resolved_settings": resolve_pos_sales_settings(row["settings"])}


# ── Connections ──────────────────────────────────────────────────────────────────────────────────────────────────


async def list_pos_connections(session: AsyncSession, company_id: UUID | str, *, include_ended: bool = False, log: Logger) -> Outcome:
  """listPosConnections: data {connections, available}, each with its resolved_settings and never its handle."""
  found = await attempt(
    session,
    f"""SELECT {_CONNECTION_COLUMNS} FROM pos_connections
         WHERE company_id = CAST(:c AS uuid) AND (:ended OR status <> 'disconnected') ORDER BY created_at DESC""",
    {"c": str(company_id), "ended": include_ended},
  )
  if found.error is not None:
    log.error("pos connections read failed", error=db_message(found.error))
    return _refused("POS_READ_FAILED")
  return _done({"connections": [_view(row) for row in found.rows], "available": pos_connect_client.is_pos_connect_configured(connect_deps)})


async def list_available_pos_venues(session: AsyncSession, company_id: UUID | str, *, log: Logger) -> Outcome:
  """listAvailablePosVenues: data {venues, providers, org_number}."""
  org_number = await company_org_number(session, company_id)
  if not org_number:
    return _refused("POS_ORG_NUMBER_MISSING")
  try:
    answer = await pos_connect_client.list_pos_venues(company_id, org_number, connect_deps)
  except PosConnectError as err:
    return _connect_failure(err)
  return _done({"venues": answer["venues"], "providers": answer["providers"], "org_number": org_number})


async def connect_pos_venue(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: Mapping[str, Any], *, dry_run: bool = False, log: Logger
) -> Outcome:
  """connectPosVenue: input provider, venue_ref, sync_from? (the first business day to read; yesterday when left out); data
  {connection}."""
  company = str(company_id)
  if await onboarding_service.is_sandbox_company(session, UUID(company)):
    return _refused("POS_SANDBOX_BLOCKED")
  org_number = await company_org_number(session, company)
  if not org_number:
    return _refused("POS_ORG_NUMBER_MISSING")

  today = today_iso_stockholm()
  given = input_.get("sync_from")
  sync_from = add_days_iso(today, -1) if given is None else given
  if not is_sane_date_string(sync_from) or sync_from >= today:
    return _refused("POS_SYNC_FROM_INVALID", sync_from=sync_from)

  provider, venue_ref = input_["provider"], input_["venue_ref"]
  existing = await attempt(
    session,
    """SELECT id FROM pos_connections
        WHERE company_id = CAST(:c AS uuid) AND provider = :provider AND venue_ref = :venue AND status <> 'disconnected'""",
    {"c": company, "provider": provider, "venue": venue_ref},
  )
  if existing.first:
    return _refused("POS_ALREADY_CONNECTED", connection_id=str(existing.first["id"]))

  if dry_run:
    return _preview(provider=provider, venue_ref=venue_ref, sync_from=sync_from)

  try:
    connection = await pos_connect_client.connect_pos_venue(company, provider=provider, venue_ref=venue_ref, org_number=org_number, deps=connect_deps)
  except PosConnectError as err:
    return _connect_failure(err)

  inserted = await attempt(
    session,
    f"""INSERT INTO pos_connections
          (company_id, provider, provider_name, venue_ref, venue_name, connection_handle, status, health, sync_from, next_run_at, created_by)
        VALUES (CAST(:c AS uuid), :provider, :provider_name, :venue, :venue_name, :handle, 'active', 'ok',
          CAST(CAST(:sync_from AS text) AS date), :now, CAST(:u AS uuid))
        RETURNING {_CONNECTION_COLUMNS}""",
    {
      "c": company,
      "provider": connection["provider"]["ref"],
      "provider_name": connection["provider"]["displayName"],
      "venue": connection["venueRef"],
      "venue_name": connection["venueName"],
      "handle": connection["connectionHandle"],
      "sync_from": sync_from,
      "now": datetime.now(UTC),
      "u": str(user_id),
    },
  )
  if inserted.error is not None or inserted.first is None:
    log.error("pos connection insert failed", error=db_message(inserted.error) if inserted.error else "no row", provider=provider)
    # Release the claim at Connect so a retry does not find the venue held by a row that does not exist.
    try:
      await pos_connect_client.disconnect_pos_connection(company, connection["connectionHandle"], connect_deps)
    except PosConnectError as err:
      # The retry rotates the handle anyway.
      log.info("pos venue release failed", code=err.code)
    return _refused("POS_ALREADY_CONNECTED" if sqlstate(inserted.error) == "23505" else "POS_CONNECT_FAILED")
  row = _view(inserted.first)
  # The route and the operation (v1, MCP) both connect here, so the event names every new connection once.
  try:
    await event_bus.emit(event(PosConnected(connection_id=row["id"], provider=row["provider"], user_id=str(user_id), company_id=company)), session=session)
  except Exception as err:
    # The connection exists; an event that could not be sent changes nothing for it.
    log.warning("pos.connected was not sent", error=repr(err), connectionId=row["id"])
  return _done({"connection": row}, created=True)


async def disconnect_pos_connection(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: Mapping[str, Any], *, dry_run: bool = False, log: Logger
) -> Outcome:
  """disconnectPosConnection: input connection_id; data {connection_id, status}."""
  scope = {"id": str(input_["connection_id"]), "c": str(company_id)}
  connection = (
    await attempt(
      session,
      """SELECT id, status, venue_name, provider_name, connection_handle FROM pos_connections
          WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)""",
      scope,
    )
  ).first
  if connection is None:
    return _refused("POS_CONNECTION_NOT_FOUND", connection_id=input_["connection_id"])
  connection_id = str(connection["id"])
  if connection["status"] == "disconnected":
    if dry_run:
      return _preview(connection_id=connection_id, already_disconnected=True)
    return _done({"connection_id": connection_id, "status": "disconnected"})
  if dry_run:
    return _preview(connection_id=connection_id, venue_name=connection["venue_name"], provider_name=connection["provider_name"])

  warnings: list[dict[str, str]] = []
  if connection["connection_handle"]:
    try:
      await pos_connect_client.disconnect_pos_connection(company_id, connection["connection_handle"], connect_deps)
    except Exception as err:
      # The local end stands either way: this ledger stops reading the venue.
      log.warning(
        "pos disconnect at Connect failed; ending locally", connectionId=connection_id, code=err.code if isinstance(err, PosConnectError) else "unknown"
      )
      warnings.append(
        {
          "code": "POS_DISCONNECT_REMOTE_FAILED",
          "message_sv": "Kopplingen är avslutad här, men Fortknox Connect kunde inte nås. Ingen mer försäljning hämtas.",
          "message_en": "The connection is ended here, but Fortknox Connect could not be reached. No more sales are fetched.",
        }
      )
  ended = await attempt(
    session,
    """UPDATE pos_connections SET status = 'disconnected', connection_handle = NULL, ended_at = :now, ended_by = CAST(:u AS uuid),
          lease_until = to_timestamp(0)
        WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)""",
    scope | {"now": datetime.now(UTC), "u": str(user_id)},
  )
  if ended.error is not None:
    log.error("pos disconnect failed", error=db_message(ended.error), connectionId=connection_id)
    return _refused("POS_DISCONNECT_FAILED")
  return _done({"connection_id": connection_id, "status": "disconnected"}, **({"warnings": warnings} if warnings else {}))


async def _unknown_accounts(session: AsyncSession, company_id: str, settings: PosSalesSettings) -> list[str]:
  """Accounts the mapping names that are neither in the chart nor standard BAS (which the engine adds when used)."""
  named = [
    *settings["tender_accounts"].values(),
    *settings["revenue_accounts"].values(),
    *settings["vat_accounts"].values(),
    settings["tips_account"],
    settings["rounding_account"],
  ]
  non_standard = [a for a in dict.fromkeys(named) if a is not None and not is_standard_bas_account(a)]
  if not non_standard:
    return []
  chart = await attempt(
    session,
    "SELECT account_number FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) AND is_active = true AND account_number = ANY(:accounts)",
    {"c": company_id, "accounts": non_standard},
  )
  present = {row["account_number"] for row in chart.rows}
  return [a for a in non_standard if a not in present]


async def update_pos_sales_settings(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: Mapping[str, Any], *, dry_run: bool = False, log: Logger
) -> Outcome:
  """updatePosSalesSettings: input connection_id, settings (a patch); data {connection_id, settings, reevaluated_days}."""
  patch = safe_parse(PosSalesSettingsPatchSchema, input_["settings"])
  if patch.data is None:
    issues = patch.error.issues if patch.error else []
    return _refused("VALIDATION_ERROR", issues=[{"code": i.code, "path": list(i.path), "message": i.message, **i.params} for i in issues[:5]])
  connection_id = str(input_["connection_id"])
  scope = {"id": connection_id, "c": str(company_id)}
  row = (
    await attempt(session, "SELECT settings FROM pos_connections WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)", scope)
  ).first
  if row is None:
    return _refused("POS_CONNECTION_NOT_FOUND", connection_id=connection_id)
  settings = apply_pos_sales_settings_patch(resolve_pos_sales_settings(row["settings"]), patch.data)
  unknown = await _unknown_accounts(session, scope["c"], settings)
  if unknown:
    return _refused("POS_SETTINGS_ACCOUNT_UNKNOWN", accounts=unknown)
  if dry_run:
    return _preview(connection_id=connection_id, settings=settings)

  stored = js_stringify({**settings, "max_rounding": json_number(settings["max_rounding"])})
  updated = await attempt(
    session,
    "UPDATE pos_connections SET settings = CAST(:settings AS jsonb) WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(:c AS uuid)",
    scope | {"settings": stored},
  )
  if updated.error is not None:
    log.error("pos settings update failed", error=db_message(updated.error), connectionId=connection_id)
    return _refused("POS_SETTINGS_FAILED")
  reevaluated = await pos_sync.reevaluate_pos_days(session, connection_id, settings)
  return _done({"connection_id": connection_id, "settings": settings, "reevaluated_days": reevaluated})


# ── Days ─────────────────────────────────────────────────────────────────────────────────────────────────────────

_DAY_FILTERS = {
  "from": "business_date >= CAST(CAST(:from AS text) AS date)",
  "to": "business_date <= CAST(CAST(:to AS text) AS date)",
  "status": "status = :status",
  "connection_id": "connection_id = CAST(CAST(:connection_id AS text) AS uuid)",
}


async def list_pos_sales_days(session: AsyncSession, company_id: UUID | str, input_: Mapping[str, Any], *, log: Logger) -> Outcome:
  """listPosSalesDays: input from?, to?, status?, connection_id?, limit?, offset?; data {days, total}."""
  limit = min(max(input_["limit"] if input_.get("limit") is not None else 60, 1), 200)
  offset = max(input_.get("offset") or 0, 0)
  given = {key: str(input_[key]) for key in _DAY_FILTERS if input_.get(key)}
  where = " AND ".join(["company_id = CAST(:c AS uuid)", *(_DAY_FILTERS[key] for key in given)])
  params = {"c": str(company_id), **given}
  days = await attempt(
    session,
    f"SELECT {_SUMMARY_COLUMNS} FROM pos_sales_days WHERE {where} ORDER BY business_date DESC LIMIT :limit OFFSET :offset",
    params | {"limit": limit, "offset": offset},
  )
  total = await attempt(session, f"SELECT count(*) AS total FROM pos_sales_days WHERE {where}", params)
  if (error := days.error or total.error) is not None:
    log.error("pos days read failed", error=db_message(error))
    return _refused("POS_READ_FAILED")
  return _done({"days": [normalize_day_summary(pos_row(row)) for row in days.rows], "total": total.rows[0]["total"]})


async def get_pos_sales_day(session: AsyncSession, company_id: UUID | str, input_: Mapping[str, Any], *, log: Logger) -> Outcome:
  """getPosSalesDay: input day_id; data {day, connection, description, proposal, reasons, acknowledgeable}. The proposal is the
  voucher this day books as, or would book as; empty while something needs a person."""
  loaded = await load_day_and_connection(session, company_id, str(input_["day_id"]))
  if loaded is None:
    return _refused("POS_DAY_NOT_FOUND", day_id=input_["day_id"])
  day, connection = loaded
  settings = resolve_pos_sales_settings(connection["settings"])
  evaluation = PosDayEvaluation(status="ready") if day["journal_entry_id"] else evaluate_pos_day(day["day"], settings)
  entry = build_pos_day_entry(day["day"], settings)
  return _done(
    {
      "day": day,
      "connection": {key: connection[key] for key in ("id", "provider", "provider_name", "venue_ref", "venue_name", "status")},
      "description": pos_day_description(day["day"], connection["venue_name"], connection["provider_name"]),
      "proposal": {"lines": entry.lines, "rounding_amount": entry.rounding_amount},
      "reasons": evaluation.reasons,
      "acknowledgeable": evaluation.acknowledgeable,
    }
  )


def _sync_result(result: pos_sync.PosSyncResult) -> dict[str, Any]:
  """PosSyncResult as the TS answered it: the optional keys only when they say something."""
  return {
    "connectionId": result.connection_id,
    "status": result.status,
    "fetched": result.fetched,
    "changed": result.changed,
    "changedAfterBooking": result.changed_after_booking,
    **({} if result.error_code is None else {"errorCode": result.error_code}),
    **({} if result.retryable is None else {"retryable": result.retryable}),
    **({"stoppedEarly": True} if result.stopped_early else {}),
  }


async def fetch_pos_sales_days(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: Mapping[str, Any], *, dry_run: bool = False, log: Logger
) -> Outcome:
  """fetchPosSalesDays: input connection_id?, business_dates? (closed days to fetch now; the regular plan, missing days and then a
  refresh, when left out); data {results}."""
  company = str(company_id)
  if await onboarding_service.is_sandbox_company(session, UUID(company)):
    return _refused("POS_SANDBOX_BLOCKED")
  business_dates: list[str] | None = input_.get("business_dates")
  bad_dates = [d for d in business_dates or [] if not is_sane_date_string(d)]
  if bad_dates:
    return _refused("VALIDATION_ERROR", business_dates=bad_dates)
  asked = input_.get("connection_id")
  active = await attempt(
    session,
    f"""SELECT id FROM pos_connections WHERE company_id = CAST(:c AS uuid) AND status = 'active'
        {"AND id = CAST(CAST(:id AS text) AS uuid)" if asked else ""}""",
    {"c": company, **({"id": str(asked)} if asked else {})},
  )
  ids = [str(row["id"]) for row in active.rows]
  if not ids:
    return _refused("POS_CONNECTION_NOT_FOUND", connection_id=asked)
  if dry_run:
    return _preview(connection_ids=ids, business_dates=business_dates)

  results = [await pos_sync.sync_pos_connection(session, id_, log=log, dates=business_dates, connect=connect_deps) for id_ in ids]
  return _done({"results": [_sync_result(r) for r in results]})
