"""The attest mails' links, without a login: ports of src/app/api/attest/** (purchasing.api.07). The token in the path is
the authentication (attest_link_route.py, attest_batch_route.py).

  GET  /attest/lista/{token}                        every invoice the batched mail listed
  POST /attest/lista/{token}/decisions              Godkänn or Neka per invoice
  GET  /attest/lista/{token}/document/{invoiceId}   the supplier's own document of one of them
  GET  /attest/{token}                              the one invoice of a single link
  POST /attest/{token}/decision                     Godkänn or Neka
  GET  /attest/{token}/document                     its document
"""

from typing import Any

from fastapi import Request
from starlette.responses import Response

from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.common.errors import error_response_from_code
from api.common.js_json import json_parse
from api.common.zod import ZodModel, safe_parse, zod_output
from api.postgres import DBSession
from api.supplier_invoices.attest_batch_route import decide_attest_batch, describe_attest_batch, with_attest_batch_token
from api.supplier_invoices.attest_inputs import AttestBatchDecisionsBody, AttestDecisionBody
from api.supplier_invoices.attest_link_route import (
  AttestTokenContext,
  attest_invoice_document_response,
  attest_link_json,
  describe_attest_link,
  with_attest_link_token,
)
from api.supplier_invoices.attest_links import consume_attest_link
from api.supplier_invoices.attest_service import approve_supplier_invoice, reject_supplier_invoice
from api.supplier_invoices.router import router


async def _read_body(request: Request, ctx: AttestTokenContext, schema: type[ZodModel]) -> dict[str, Any] | Response:
  try:
    raw = json_parse(await request.body())
  except (ValueError, RecursionError) as error:
    ctx.log.warning("attest answer is not JSON", message=str(error))
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"reason": "invalid_json"})
  parsed = safe_parse(schema, raw)
  if parsed.error is not None:
    issues = [".".join(str(part) for part in issue.path) for issue in parsed.error.issues]
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"issues": issues})
  return zod_output(parsed.data)


@router.get("/attest/lista/{token}", summary="What the batched attest mail's link shows", response_model=None)
async def get_attest_batch(session: DBSession, token: str) -> Response:
  async def read(ctx: AttestTokenContext) -> Response:
    return attest_link_json(await describe_attest_batch(ctx.session, ctx.row))

  return await with_attest_batch_token(session, token, "attest_batch.read", read)


@router.post("/attest/lista/{token}/decisions", summary="Answer the batched attest mail", response_model=None)
async def post_attest_batch_decisions(request: Request, session: DBSession, token: str) -> Response:
  """Each decision runs the attest service as the attester the link names; one that is refused or fails leaves the others
  recorded, and the answer says how each went."""

  async def decide(ctx: AttestTokenContext) -> Response:
    body = await _read_body(request, ctx, AttestBatchDecisionsBody)
    if isinstance(body, Response):
      return body
    return attest_link_json(await decide_attest_batch(ctx, body["decisions"]))

  return await with_attest_batch_token(session, token, "attest_batch.decide", decide)


@router.get("/attest/lista/{token}/document/{invoice_id}", summary="The document of an invoice the attest mail listed", response_model=None)
async def get_attest_batch_document(session: DBSession, token: str, invoice_id: str) -> Response:
  async def document(ctx: AttestTokenContext) -> Response:
    if invoice_id not in ctx.row["invoice_ids"]:
      return error_response_from_code("NOT_FOUND", ctx.log, request_id=ctx.request_id, reason="invoice not listed in the attest batch")
    return await attest_invoice_document_response(ctx, invoice_id)

  return await with_attest_batch_token(session, token, "attest_batch.document", document)


@router.get("/attest/{token}", summary="What the attest mail's link shows", response_model=None)
async def get_attest_link(session: DBSession, token: str) -> Response:
  """The company, the invoice, who registered it, where the attest stands and whether this attester may approve or reject
  it now."""

  async def read(ctx: AttestTokenContext) -> Response:
    return attest_link_json(await describe_attest_link(ctx))

  return await with_attest_link_token(session, token, "attest_link.read", read)


@router.post("/attest/{token}/decision", summary="Approve or reject through the attest mail's link", response_model=None)
async def post_attest_link_decision(request: Request, session: DBSession, token: str) -> Response:
  """Runs the attest service as the attester the link names (source 'email_link') and consumes the link once the decision
  is recorded. A refusal (not allowed, already given, no longer waiting) leaves the link as it was."""

  async def decide(ctx: AttestTokenContext) -> Response:
    body = await _read_body(request, ctx, AttestDecisionBody)
    if isinstance(body, Response):
      return body

    def refused(outcome: OperationOutcome) -> Response:
      details = {} if outcome.details is None else {"details": outcome.details}
      return error_response_from_code(outcome.code or "INTERNAL_ERROR", ctx.log, request_id=ctx.request_id, **details)

    invoice_id = ctx.row["supplier_invoice_id"]
    if body["decision"] == "approve":
      outcome = await approve_supplier_invoice(ctx.op, invoice_id, source="email_link")
      if not outcome.ok:
        return refused(outcome)
      await consume_attest_link(ctx.session, ctx.row["id"])
      data = outcome.data
      attested = data["approved"] or bool(data["invoice"]["approved_at"])
      return attest_link_json({"decision": "approved", "attested": attested, "remaining_count": len(data["attest"]["remaining"])})
    outcome = await reject_supplier_invoice(ctx.op, invoice_id, comment=body.get("comment"), source="email_link")
    if not outcome.ok:
      return refused(outcome)
    # The rejection already consumed every open link of the invoice, this one included.
    return attest_link_json({"decision": "rejected", "attested": False, "remaining_count": 0})

  return await with_attest_link_token(session, token, "attest_link.decide", decide)


@router.get("/attest/{token}/document", summary="The document of the invoice the attest mail's link names", response_model=None)
async def get_attest_link_document(session: DBSession, token: str) -> Response:
  async def document(ctx: AttestTokenContext) -> Response:
    return await attest_invoice_document_response(ctx, ctx.row["supplier_invoice_id"])

  return await with_attest_link_token(session, token, "attest_link.document", document)
