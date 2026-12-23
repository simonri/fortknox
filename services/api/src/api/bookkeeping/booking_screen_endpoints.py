"""GET /bookkeeping/booking-screen: what Accounted's /bokfor server page (src/app/(dashboard)/bokfor/page.tsx) read
before it rendered, for the web route."""

from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.bookkeeping.router import router
from api.bookkeeping.rows import pg_row
from api.common.errors import error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.documents import repository as documents_repository
from api.documents.inbox_available import read_available_inbox_docs


@router.get("/bookkeeping/booking-screen", summary="The bank row the booking screen opens, with the receipt found for it", response_model=None)
@with_route_context("bookkeeping.booking_screen")
async def get_booking_screen(request: Request, ctx: RouteContext) -> Response:
  """`transaktion` names the bank row: a row of another company, or none, is not found. `underlag` names the inbox
  document found for it, held and never pinned: only while it is still free (no verifikat, no other bank row) and the
  row is open without underlag. A read that fails is said (`found_failed`), so the row is not booked without the
  receipt by mistake; one taken meanwhile is simply not held."""
  transaction_id = request.query_params.get("transaktion")
  found_item_id = request.query_params.get("underlag")
  read = await documents_repository.fetch(
    ctx.session,
    "SELECT * FROM transactions WHERE company_id = :c AND id = CAST(CAST(:id AS text) AS uuid)",
    {"c": ctx.company_id, "id": transaction_id},
  )
  if read.first is None:
    return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id)
  transaction = pg_row(read.first)
  found: dict[str, Any] | None = None
  found_failed = False
  if found_item_id and not transaction["journal_entry_id"] and not transaction["document_id"]:
    docs = await read_available_inbox_docs(ctx.session, ctx.company_id, inbox_item_id=found_item_id)
    found = pg_row(docs.data[0]) if docs.data else None
    found_failed = docs.error is not None
  return JSONResponse({"data": {"transaction": transaction, "found": found, "found_failed": found_failed}})
