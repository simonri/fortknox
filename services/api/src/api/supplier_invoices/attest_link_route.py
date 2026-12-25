"""The door of the token routes under /attest/{token}: port of src/lib/supplier-invoices/attest-link-route.ts (ported
early by purchasing.api.07).

The attest mail's link (attest_links.py) is the authentication, so every route resolves the token first and then runs the
SAME attest service as the dashboard, as the attester the link was minted for, for the company the link names. No login;
a per-token budget bounds a leaked link; the clear token is never logged (the logger gets the link id). Every way a token
fails (malformed, unknown, expired, used) answers the same 404, and so does a link whose attester's attest can no longer
count, or whose company is archived.
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import structlog
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse, Response

from api.accounts.ops import attempt
from api.auth.invoicer_role import is_attest_role
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.rows import pg_row
from api.bookkeeping.storage_key import download_document_object
from api.bookkeeping.storage_proxy import OPAQUE_DOCUMENT_CSP, inline_safe_mime_type
from api.common.content_disposition import content_disposition
from api.common.db import DBContext, set_session_context
from api.common.errors import error_response, error_response_from_code
from api.common.http import PRIVATE_NO_STORE_HEADERS
from api.common.token_rate_limit import TokenRateLimiter, create_token_rate_limiter
from api.common.zod import js_trim
from api.companies.company_access import read_live_membership
from api.logging import Logger
from api.supplier_invoices.attest_batches import TokenRefusal
from api.supplier_invoices.attest_links import AttestLinkRow, resolve_attest_link
from api.supplier_invoices.attest_policy_read import read_rows
from api.supplier_invoices.attest_service import AttestPerson, get_supplier_invoice_attest_state, load_attest_people
from api.transactions.bank_feed_invites import is_valid_invite_token_format

# 30 requests per token per 10 minutes: one page, the PDF, one decision and a few reloads. Process-local.
limiter = create_token_rate_limiter(max=30, window_ms=10 * 60_000)


@dataclass(frozen=True, slots=True)
class AttestTokenContext:
  """What a token route gets: the row the token opened (a link or a batch), and the operation context the attest service
  takes: the row's company, acting as its attester."""

  row: dict[str, Any]
  op: OperationContext
  log: Logger
  request_id: str

  @property
  def session(self) -> AsyncSession:
    return self.op.session


async def attester_can_still_decide(session: AsyncSession, row: Mapping[str, Any]) -> bool:
  """The link's attester still holds a role whose attest counts (is_attest_role) in a company that is still live: what
  opens the single link and the batched mail's list alike. Whether the policy still names them is the attest service's
  ruling on the decision."""
  membership = await read_live_membership(session, row["attester_user_id"], row["company_id"])
  return membership is not None and is_attest_role(membership.role)


async def run_token_door(
  session: AsyncSession,
  token: str,
  handler: Callable[[AttestTokenContext], Awaitable[Response]],
  *,
  operation: str,
  surface: str,
  noun: str,
  budget: TokenRateLimiter,
  resolve: Callable[[AsyncSession, str], Awaitable[dict[str, Any] | TokenRefusal]],
) -> Response:
  """The gates every token route shares, in order; `operation` names it in the logs ('attest_link.decide')."""
  request_id = str(uuid4())
  log: Logger = structlog.get_logger(surface).bind(requestId=request_id, operation=operation)
  if not is_valid_invite_token_format(token):
    return error_response_from_code("NOT_FOUND", log, request_id=request_id, reason=f"malformed {noun} token")
  if not budget.allow(token):
    return error_response_from_code("RATE_LIMITED", log, request_id=request_id, reason=f"{noun} token over its budget")
  try:
    row = await resolve(session, token)
    if isinstance(row, str):
      return error_response_from_code("NOT_FOUND", log, request_id=request_id, reason=f"{noun} {row}")
    company_id = UUID(row["company_id"])
    row_log: Logger = log.bind(companyId=row["company_id"], **{"attestLinkId" if noun == "attest link" else "attestBatchId": row["id"]})
    await set_session_context(session, DBContext(company_id=company_id))
    if not await attester_can_still_decide(session, row):
      reason = f"{noun} of someone whose attest no longer counts in a live company"
      return error_response_from_code("NOT_FOUND", row_log, request_id=request_id, reason=reason)
    op = OperationContext(session=session, company_id=company_id, user_id=UUID(row["attester_user_id"]), log=row_log)
    return await handler(AttestTokenContext(row=row, op=op, log=row_log, request_id=request_id))
  except Exception as error:
    return error_response(error, log, request_id=request_id)


async def with_attest_link_token(session: AsyncSession, token: str, operation: str, handler: Callable[[AttestTokenContext], Awaitable[Response]]) -> Response:
  """A route of the single invoice's link."""
  return await run_token_door(
    session, token, handler, operation=operation, surface="attest-link", noun="attest link", budget=limiter, resolve=resolve_attest_link
  )


def _name_of(person: AttestPerson | None) -> str | None:
  if person is None:
    return None
  return person["name"] if person["name"] is not None else person["email"]


async def load_company_name(session: AsyncSession, company_id: str) -> str:
  result = await attempt(session, "SELECT name FROM companies WHERE id = CAST(:c AS uuid)", {"c": company_id})
  return js_trim((result.first or {}).get("name") or "") or "Företaget"


async def describe_attest_link(ctx: AttestTokenContext) -> dict[str, Any]:
  """What the page under /attest/<token> shows: the invoice, who registered it, where the attest stands. `state` is open
  (the decision is the attester's to make), attested (already done) or closed (no longer waiting for attest)."""
  link: AttestLinkRow = ctx.row
  rows = await read_rows(
    ctx.session,
    """SELECT si.user_id, si.supplier_invoice_number, si.arrival_number, si.invoice_date, si.due_date, si.total, si.currency, si.document_id,
              si.approved_at, s.name AS supplier_name
         FROM supplier_invoices si LEFT JOIN suppliers s ON s.id = si.supplier_id
        WHERE si.company_id = CAST(:c AS uuid) AND si.id = CAST(:id AS uuid)""",
    {"c": link["company_id"], "id": link["supplier_invoice_id"]},
  )
  company_name = await load_company_name(ctx.session, link["company_id"])
  outcome = await get_supplier_invoice_attest_state(ctx.op, link["supplier_invoice_id"])
  if not rows or not outcome.ok:
    raise RuntimeError("Attest state not readable for the link")
  invoice, attest = pg_row(rows[0]), outcome.data
  people = await load_attest_people(ctx.session, [invoice["user_id"], link["attester_user_id"]])
  viewer = attest["viewer"]
  return {
    "company_name": company_name,
    "attester_name": _name_of(people.get(link["attester_user_id"])),
    "invoice": {
      **{key: invoice[key] for key in ("supplier_name", "supplier_invoice_number", "arrival_number", "invoice_date", "due_date", "total", "currency")},
      "has_document": bool(invoice["document_id"]),
    },
    "registered_by": _name_of(people.get(invoice["user_id"])),
    "state": "attested" if invoice["approved_at"] else "closed" if viewer["reason"] == "not_pending" else "open",
    "may_approve": viewer["may_approve"],
    "may_reject": viewer["may_reject"],
    "reason": viewer["reason"],
    "approved_names": [name for person in attest["approved"] if (name := _name_of(person))],
    "remaining_names": [name for person in attest["remaining"] if (name := _name_of(person))],
    "mode": attest["policy"]["mode"],
    "stage": attest["stage"],
    "acts_for_name": _name_of(attest["acts_for"]),
    "expires_at": link["expires_at"],
  }


def attest_link_json(data: Any) -> Response:
  return JSONResponse({"data": data}, headers=PRIVATE_NO_STORE_HEADERS)


_EXTENSION_MIME_MAP = {"pdf": "application/pdf", "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}


async def attest_invoice_document_response(ctx: AttestTokenContext, invoice_id: str) -> Response:
  """The supplier's own invoice document, for the attest pages a mail's link opens without a login: only the document of
  the invoice the caller's link covers, streamed inline the way /documents/{id}/inline does, under the opaque CSP for
  anything that is not a PDF or a picture."""

  def missing(reason: str) -> Response:
    return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id, reason=reason)

  company_id = ctx.row["company_id"]
  invoice = await attempt(
    ctx.session,
    "SELECT document_id FROM supplier_invoices WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
    {"c": company_id, "id": invoice_id},
  )
  document_id = (invoice.first or {}).get("document_id")
  if document_id is None:
    return missing("attest link invoice without a document")
  document = await attempt(
    ctx.session,
    "SELECT file_name, mime_type, storage_path FROM document_attachments WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
    {"c": company_id, "id": str(document_id)},
  )
  row = document.first
  if row is None:
    return missing("attest link document missing")
  # Only a key inside the invoice's company is read (storage_key.py).
  download = await download_document_object(row["storage_path"], company_id)
  if download.error or download.data is None:
    return missing("attest link document not downloadable")
  mime_type, extension = row["mime_type"], row["file_name"].lower().split(".")[-1]
  if not mime_type or mime_type == "application/octet-stream":
    mime_type = _EXTENSION_MIME_MAP.get(extension, "application/octet-stream")
  headers = {
    "Content-Type": mime_type,
    "Content-Disposition": content_disposition("inline", row["file_name"]),
    **PRIVATE_NO_STORE_HEADERS,
    "X-Content-Type-Options": "nosniff",
  }
  if not inline_safe_mime_type(mime_type):
    headers["Content-Security-Policy"] = OPAQUE_DOCUMENT_CSP
  return Response(download.data, headers=headers)
