"""The company's calendar subscription (port of src/app/api/calendar/feed/route.ts and calendar/feed/[token]/route.ts)."""

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from fastapi import Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import ConfigDict
from starlette.responses import Response

from api.accounts.ops import attempt
from api.bookkeeping.credit_note_state import EXCLUDE_CREDIT_NOTES_SQL
from api.bookkeeping.rows import pg_row
from api.common.dates import add_months_iso, today_iso_stockholm
from api.common.db.context import DBContext, set_session_context
from api.common.error_messages import get_error_message
from api.common.file_response import file_response
from api.common.invariants.uuid import is_uuid
from api.common.logger import create_logger
from api.common.route_context import RouteContext, with_route_context
from api.common.token_rate_limit import create_token_rate_limiter
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, RefineCtx, ZBool, ZodModel, zod_output, zod_refine
from api.companies.company_access import read_live_membership
from api.deadlines.rows import DEADLINE_COLUMNS
from api.invoices.matchable_statuses import OWED_INVOICE_STATUSES
from api.postgres import AsyncSession, DBSession
from api.settings import Environment, settings
from api.tax.ics_generator import generate_calendar_feed
from api.tax.router import router

log = create_logger("api/calendar/feed-token")

_NO_ROWS = {"code": "PGRST116", "message": "JSON object requested, multiple (or no) rows returned"}
"""PostgREST's answer to `.single()` with zero rows."""


class UpdateFeedSchema(ZodModel):
  """Only the two content toggles are user-settable. Strict: a raw JSON body passed into the update would let a caller set
  feed_token (token fixation on a public URL), expires_at or access_count."""

  model_config = ConfigDict(extra="forbid")

  include_tax_deadlines: ZBool = OMIT
  include_invoices: ZBool = OMIT

  @zod_refine
  def _refine(self) -> "UpdateFeedSchema":
    ctx = RefineCtx()
    if not self.model_fields_set:
      ctx.add("Nothing to update")
    ctx.done()
    return self


_FEED_COLUMNS = (
  "id, user_id, company_id, is_active, include_tax_deadlines, include_invoices, last_accessed_at, access_count, created_at, updated_at, expires_at, feed_token"
)


def _feed_response(row: Any) -> Response:
  """The feed with the two forms of its subscription link.

  Fails closed in production: the setting's http:// default would mint a link that carries the feed's bearer token over an
  unencrypted channel."""
  if settings.ENV == Environment.production and not ("API_BASE_URL" in settings.model_fields_set and settings.API_BASE_URL):
    raise RuntimeError("FORTKNOX_API_BASE_URL must be set in production")
  feed = pg_row(row)
  url = f"{settings.API_BASE_URL.rstrip('/')}/calendar/feed/{feed['feed_token']}"
  return JSONResponse({"data": {**feed, "webcalUrl": f"webcal://{url.partition('://')[2]}", "httpsUrl": url}})


def _failure(error: Any) -> Response:
  return JSONResponse({"error": get_error_message(error)}, status_code=500)


@router.get("/calendar/feed", summary="The company's calendar feed", response_model=None)
@with_route_context("calendar_feed.get")
async def get_feed(ctx: RouteContext) -> Response:
  result = await attempt(ctx.session, f"SELECT {_FEED_COLUMNS} FROM calendar_feeds WHERE company_id = :c", {"c": ctx.company_id})
  if result.error is not None:
    return _failure(result.error)
  return JSONResponse({"data": None}) if result.first is None else _feed_response(result.first)


@router.post("/calendar/feed", summary="Create the company's calendar feed", response_model=None)
@with_route_context("calendar_feed.create", require_write=True)
async def create_feed(ctx: RouteContext) -> Response:
  existing = await attempt(ctx.session, "SELECT id FROM calendar_feeds WHERE company_id = :c", {"c": ctx.company_id})
  if existing.first is not None:
    return JSONResponse({"error": "Calendar feed already exists"}, status_code=409)
  result = await attempt(
    ctx.session,
    f"""
      INSERT INTO calendar_feeds (user_id, company_id, feed_token, is_active, include_tax_deadlines, include_invoices)
      VALUES (:u, :c, :token, true, true, true) RETURNING {_FEED_COLUMNS}
    """,
    {"u": ctx.user.id, "c": ctx.company_id, "token": str(uuid4())},
  )
  return _failure(result.error) if result.first is None else _feed_response(result.first)


@router.put("/calendar/feed", summary="Update the calendar feed's content", response_model=None)
@with_route_context("calendar_feed.update", require_write=True)
async def update_feed(request: Request, ctx: RouteContext) -> Response:
  try:
    body = zod_output(await validate_body(request, UpdateFeedSchema, log=ctx.log, operation="calendar_feed.update"))
  except ValidationFailed as failed:
    return failed.response
  result = await attempt(
    ctx.session,
    f"UPDATE calendar_feeds SET {', '.join(f'{column} = :{column}' for column in body)} WHERE company_id = :c RETURNING {_FEED_COLUMNS}",
    {**body, "c": ctx.company_id},
  )
  return _failure(result.error or _NO_ROWS) if result.first is None else _feed_response(result.first)


@router.delete("/calendar/feed", summary="Replace the calendar feed's link", response_model=None)
@with_route_context("calendar_feed.rotate_token", require_write=True)
async def rotate_feed_token(ctx: RouteContext) -> Response:
  """A new token: the old link stops working."""
  result = await attempt(
    ctx.session,
    f"UPDATE calendar_feeds SET feed_token = :token, access_count = 0, last_accessed_at = NULL WHERE company_id = :c RETURNING {_FEED_COLUMNS}",
    {"token": str(uuid4()), "c": ctx.company_id},
  )
  return _failure(result.error or _NO_ROWS) if result.first is None else _feed_response(result.first)


# ── the public feed ──────────────────────────────────────────────────────────────────────────────────────────

# 60 requests per minute per token, process-local.
feed_rate_limiter = create_token_rate_limiter(max=60, window_ms=60_000)


async def _feed_deadlines(session: AsyncSession, params: dict[str, Any]) -> list[dict[str, Any]]:
  """Always read: include_tax_deadlines only hides SYSTEM rows (the generator filters by source), while user-created
  deadlines always appear."""
  result = await attempt(
    session,
    f"""
      SELECT {DEADLINE_COLUMNS} FROM deadlines d
       WHERE company_id = :c AND dismissed_at IS NULL
         AND due_date BETWEEN CAST(CAST(:from_date AS text) AS date) AND CAST(CAST(:to_date AS text) AS date)
       ORDER BY due_date, id
    """,
    params,
  )
  if result.error is not None:
    raise result.error
  return [pg_row(row) for row in result.rows]


async def _feed_invoices(session: AsyncSession, params: dict[str, Any]) -> list[dict[str, Any]]:
  """Invoices with a real due date to remind about: drafts, cancelled and credited invoices have no payable due date and
  would leak speculative amounts into the subscriber's calendar. Neither has a credit note: it is never owed, whatever its
  status (crm#1435). A quote's due_date only mirrors its expiry; proformas and delivery notes are not owed."""
  result = await attempt(
    session,
    f"""
      SELECT i.id, i.invoice_number, i.due_date, i.total, i.currency, i.status, c.name AS customer_name
        FROM (SELECT * FROM invoices WHERE company_id = :c AND {EXCLUDE_CREDIT_NOTES_SQL}) i LEFT JOIN customers c ON c.id = i.customer_id
       WHERE i.status = ANY(CAST(:statuses AS text[])) AND i.document_type = 'invoice'
         AND i.due_date BETWEEN CAST(CAST(:from_date AS text) AS date) AND CAST(CAST(:to_date AS text) AS date)
       ORDER BY i.due_date, i.id
    """,
    {**params, "statuses": [*OWED_INVOICE_STATUSES, "paid"]},
  )
  if result.error is not None:
    raise result.error
  return [{**row, "customer": {"name": row["customer_name"]}} for row in map(pg_row, result.rows)]


@router.get("/calendar/feed/{token}", summary="A calendar feed as iCalendar", response_model=None)
async def get_public_feed(session: DBSession, token: str) -> Response:
  """No sign-in: the token IS the authentication."""
  if not is_uuid(token):
    return PlainTextResponse("Invalid token", status_code=400)
  if not feed_rate_limiter.allow(token):
    return PlainTextResponse("Too many requests", status_code=429)

  feed = (await attempt(session, f"SELECT {_FEED_COLUMNS} FROM calendar_feeds WHERE feed_token = :token AND is_active", {"token": token})).first
  if feed is None:
    return PlainTextResponse("Feed not found or inactive", status_code=404)
  if feed["expires_at"] is not None and feed["expires_at"] < datetime.now(UTC):
    return PlainTextResponse("Feed token has expired", status_code=410)
  await set_session_context(session, DBContext(company_id=feed["company_id"], actor_type="system", actor_label="calendar-feed"))

  # The token authenticates the feed, but the feed's creator must still reach the company: offboarding (removal from
  # company_members) and archiving must both stop the feed, or a subscribed calendar keeps receiving the company's
  # deadlines and invoice details indefinitely.
  try:
    membership = await read_live_membership(session, feed["user_id"], feed["company_id"])
  except Exception as error:
    log.error("Error reading the feed creator's membership", error, {"feedId": str(feed["id"])})  # noqa: TRY400 - the TS log.error
    return PlainTextResponse("Failed to generate calendar feed", status_code=500)
  if membership is None:
    return PlainTextResponse("Feed not found or inactive", status_code=404)

  await attempt(session, "UPDATE calendar_feeds SET last_accessed_at = now(), access_count = access_count + 1 WHERE id = :id", {"id": feed["id"]})

  # 3 months back, 12 months forward from the Swedish calendar day.
  today = today_iso_stockholm()
  params = {"c": feed["company_id"], "from_date": add_months_iso(today, -3), "to_date": add_months_iso(today, 12)}
  try:
    ics = generate_calendar_feed(
      await _feed_deadlines(session, params),
      await _feed_invoices(session, params) if feed["include_invoices"] else [],
      include_tax_deadlines=feed["include_tax_deadlines"],
      include_invoices=feed["include_invoices"],
    )
  except Exception as error:
    log.error("Error generating ICS feed", error, {"feedId": str(feed["id"])})  # noqa: TRY400 - the TS log.error
    return PlainTextResponse("Failed to generate calendar feed", status_code=500)
  return file_response(
    ics,
    filename="fortknox.ics",
    content_type="text/calendar; charset=utf-8",
    cache_control="no-cache, no-store, must-revalidate",
    headers={"Pragma": "no-cache", "Expires": "0"},
  )
