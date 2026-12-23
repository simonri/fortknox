"""POST /invoices/self-billed (src/app/api/invoices/self-billed/route.ts, invoicing.api.02), registered on the invoices
router: register a self-billing invoice we RECEIVED (mottagen självfaktura, ML 17 kap 15§). It books exactly like a
customer invoice; the counterparty's number is stored in external_invoice_number and our own series is never used
(BFL 5 kap 6§). The logic lives in api.invoices.self_billed_sale, shared with the public v1 create.
"""

from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common.api_schemas.invoices import CreateSelfBillingInvoiceSchema
from api.common.errors import error_response, error_response_from_code
from api.common.js_json import json_parse
from api.common.route_context import RouteContext, with_route_context
from api.common.zod import ZodValidationError, parse, zod_output
from api.invoices.endpoints import router
from api.invoices.self_billed_sale import create_self_billed_sale_invoice
from api.logging import Logger
from api.money import js_math_round


def _map_failure(failure: dict[str, Any], log: Logger, request_id: str) -> Response:
  code = failure["code"]
  if code == "customer_not_found":
    return error_response_from_code("INVOICE_CUSTOMER_NOT_FOUND", log, request_id=request_id, details={"customerId": failure["customerId"]})
  if code == "vat_rule_violation":
    return error_response_from_code(
      "INVOICE_CREATE_VAT_RULE_VIOLATION",
      log,
      request_id=request_id,
      details={"attemptedRate": failure["attemptedRate"], "allowedRates": failure["allowedRates"], "customerType": failure["customerType"]},
    )
  if code == "fx_rate_unavailable":
    return JSONResponse(
      {
        "error": f"Kunde inte hämta växelkurs för {failure['currency']} på fakturadatumet ({failure['invoiceDate']}). Försök igen senare.",
        "type": "validation_error",
      },
      status_code=400,
    )
  if code == "no_fiscal_period":
    return JSONResponse({"error": "Ingen öppen bokföringsperiod för fakturadatumet", "type": "validation_error"}, status_code=400)
  if code == "insert_failed":
    details = {k: failure[k] for k in ("stage", "pgCode", "pgMessage") if failure.get(k) is not None}
    return error_response_from_code("INVOICE_CREATE_INSERT_FAILED", log, request_id=request_id, details=details)
  if code == "vat_breakdown_mismatch":
    # The service works in fractions; the form sent percent rates.
    mismatch = failure["details"]
    return error_response_from_code(
      "VAT_BREAKDOWN_MISMATCH", log, request_id=request_id, details={**mismatch, "rate": int(js_math_round(mismatch["rate"] * 100))}
    )
  details = {k: failure[k] for k in ("pgCode", "pgMessage") if failure.get(k) is not None}
  return error_response_from_code("INVOICE_CREATE_ITEMS_FAILED", log, request_id=request_id, details=details)


@router.post("/invoices/self-billed", summary="Register a received self-billing invoice", response_model=None)
@with_route_context("invoice.self_billed.create", require_write=True)
async def create_self_billed_invoice(request: Request, ctx: RouteContext) -> Response:
  try:
    raw_body = json_parse(await request.body())
  except (ValueError, RecursionError):
    return JSONResponse({"error": "Invalid JSON in request body", "type": "validation_error"}, status_code=400)

  try:
    input_ = zod_output(parse(CreateSelfBillingInvoiceSchema, raw_body))
  except ZodValidationError as e:
    ctx.log.warning("self-billed invoice validation failed", issueCount=len(e.issues))
    return JSONResponse(
      {
        "error": "Validation failed",
        "type": "validation_error",
        "errors": [{"field": ".".join(str(p) for p in i.path), "message": i.message, "code": i.code} for i in e.issues],
      },
      status_code=400,
    )

  self_billed_input = {
    "customer_id": input_["customer_id"],
    "external_invoice_number": input_["external_invoice_number"],
    "self_billing_agreement_ref": input_.get("self_billing_agreement_ref"),
    "invoice_date": input_["invoice_date"],
    "received_date": input_["received_date"],
    "due_date": input_["due_date"],
    "currency": input_["currency"],
    "notes": input_.get("notes"),
    "items": [{k: it[k] for k in ("description", "quantity", "unit", "unit_price", "vat_rate") if k in it} for it in input_["items"]],
    "vat_breakdown": input_.get("vat_breakdown"),
  }

  try:
    result = await create_self_billed_sale_invoice(ctx.session, ctx.company_id, ctx.user.id, self_billed_input)
  except Exception as err:
    return error_response(err, ctx.log, request_id=ctx.request_id)
  if not result.ok:
    assert result.failure is not None
    return _map_failure(result.failure, ctx.log, ctx.request_id)
  return JSONResponse(jsonable_encoder({"data": result.invoice}))
