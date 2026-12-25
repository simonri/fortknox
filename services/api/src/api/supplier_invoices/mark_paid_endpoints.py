"""The manual supplier payment: ports of src/app/api/supplier-invoices/[id]/mark-paid/route.ts and
mark-paid/preview/route.ts.

  POST /supplier-invoices/{id}/mark-paid           "Registrera betalning": book a payment and settle the invoice
  GET  /supplier-invoices/{id}/mark-paid/preview   the verifikat the POST would book, read-only

The rules and the booking are invoicing's api.invoices.settle_supplier_payment, shared with the v1 door; the POST owns
the request and the dialog's last-used payment account, the preview only its rows. `amount` is in the invoice's
currency; every verifikat row is SEK.
"""

from typing import Annotated, Any

from fastapi import Request
from starlette.responses import JSONResponse, Response

from api.accounts.ops import attempt
from api.agent import service as agent
from api.bookkeeping import chart_vat_treatments
from api.bookkeeping import supplier_invoice_entries as entries
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.rows import pg_row, pg_value
from api.common.api_schemas.purchasing import MarkSupplierInvoicePaidSchema
from api.common.errors import error_response_from_code
from api.common.invariants.iso_date import ISO_DATE_RE
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZCoerceNumber, ZodModel, ZString, gt, min_len, regex, safe_parse, zod_output
from api.companies import settings_writer
from api.dimensions.resolver import coerce_dimensions_bag
from api.invoices import settle_supplier_payment
from api.money import round_ore_double, to_double
from api.supplier_invoices.router import router


async def _fetch_invoice(ctx: RouteContext, invoice_id: str, supplier_columns: str) -> dict[str, Any] | None:
  """`.select('*, supplier:suppliers(...), items:supplier_invoice_items(*)').eq('id').eq('company_id').single()`: the
  embeds scoped to the invoice's company, the items in (sort_order, created_at, id) order. A non-uuid id is not
  found, as PostgREST's 22P02 took the same branch."""
  result = await attempt(
    ctx.session,
    f"""SELECT si.*,
              (SELECT {supplier_columns} FROM suppliers s WHERE s.id = si.supplier_id AND s.company_id = si.company_id) AS supplier,
              COALESCE((SELECT json_agg(i ORDER BY i.sort_order, i.created_at, i.id) FROM supplier_invoice_items i
                         WHERE i.supplier_invoice_id = si.id), '[]'::json) AS items
         FROM supplier_invoices si WHERE si.id = CAST(CAST(:id AS text) AS uuid) AND si.company_id = :c""",
    {"id": invoice_id, "c": ctx.company_id},
  )
  if result.error is not None or result.first is None:
    return None
  return pg_row(result.first)


@router.post("/supplier-invoices/{invoice_id}/mark-paid", summary="Mark a supplier invoice as paid", response_model=None)
@with_route_context("supplier_invoice.mark_paid", require_write=True)
async def mark_supplier_invoice_paid(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  op_log = ctx.log.bind(supplierInvoiceId=invoice_id)
  try:
    body: dict[str, Any] = zod_output(await validate_body(request, MarkSupplierInvoicePaidSchema, log=op_log, operation="supplier_invoice.mark_paid"))
  except ValidationFailed as failed:
    return failed.response
  input_ = settle_supplier_payment.supplier_settlement_input(body)

  invoice = await _fetch_invoice(ctx, invoice_id, "row_to_json(s)")
  if invoice is None:
    return error_response_from_code("SI_NOT_FOUND", op_log, request_id=ctx.request_id)

  op_ctx = OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=op_log)
  planned = await settle_supplier_payment.plan_supplier_settlement(op_ctx, invoice, input_)
  if not planned.ok:
    return agent.session_failure_response(planned, op_log, ctx.request_id)
  settled = await settle_supplier_payment.book_supplier_settlement(op_ctx, planned.data, {"user_id": str(ctx.user.id), "actor_type": "user"})
  if not settled.ok:
    return agent.session_failure_response(settled, op_log, ctx.request_id)

  # Remember the chosen payment account for the next dialog, only when the caller picked one (the MCP / agent path
  # sends none and must not churn the setting).
  payment_account = input_.get("payment_account")
  if payment_account and payment_account != planned.data["last_payment_account"]:
    remembered = await settings_writer.write_company_settings(ctx.session, ctx.user.id, ctx.company_id, {"last_supplier_payment_account": payment_account})
    # A company setting: a member's choice is not kept. Never a failed payment.
    if not remembered.ok:
      op_log.info("last_supplier_payment_account not kept", code=remembered.code)

  result = settled.data
  payload: dict[str, Any] = {
    "success": True,
    "status": result["new_status"],
    "paid_amount": result["new_paid_amount"],
    "remaining_amount": result["new_remaining"],
    "journal_entry_id": result["journal_entry_id"],
  }
  # The registration verifikat this payment booked first, when it did.
  if result["registration_journal_entry_id"]:
    payload["registration_journal_entry_id"] = result["registration_journal_entry_id"]
  if settled.warnings:
    payload["warnings"] = [{"code": w["code"], "message": w["message_sv"]} for w in settled.warnings]
  return JSONResponse(pg_value(payload))


class _PreviewQuery(ZodModel):
  amount: Annotated[ZCoerceNumber, gt(0)]
  payment_account: Annotated[ZString, min_len(1)] = OMIT
  # The SEK that left the payment account, as the POST body's amount_sek.
  amount_sek: Annotated[ZCoerceNumber, gt(0)] = OMIT
  # The POST body's payment_date; omitted, today, as in the POST.
  payment_date: Annotated[ZString, regex(ISO_DATE_RE)] = OMIT


def _preview_line(line: dict[str, Any]) -> dict[str, Any]:
  """What the grid holds is what gets booked: a row keeps the bag it came with."""
  out = {
    "account_number": line["account_number"],
    "debit_amount": line["debit_amount"],
    "credit_amount": line["credit_amount"],
    "description": line.get("line_description") or "",
  }
  if line.get("dimensions"):
    out["dimensions"] = line["dimensions"]
  return out


@router.get("/supplier-invoices/{invoice_id}/mark-paid/preview", summary="Preview the supplier payment verifikat", response_model=None)
@with_route_context("supplier_invoice.mark_paid_preview")
async def preview_supplier_invoice_payment(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """A deferring company's unbooked invoice (defer_invoice_booking) is booked first by the Bokför step:
  `registration_entry` is that verifikat, as its dry run builds it, and `lines` the payment that clears it.
  `clearing_sek` / `paid_sek` say what leaves 2440 and the payment account."""
  params = request.query_params
  raw = {key: params[key] for key in ("payment_account", "amount_sek", "payment_date") if params.get(key) is not None}
  parsed = safe_parse(_PreviewQuery, {"amount": params.get("amount"), **raw})
  if not parsed.success:
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id)
  query: dict[str, Any] = zod_output(parsed.data)
  amount_sek = query.get("amount_sek")

  # supplier_type drives the reverse-charge lines of the cash entry and the name goes into its line text.
  invoice = await _fetch_invoice(ctx, invoice_id, "json_build_object('supplier_type', s.supplier_type, 'name', s.name)")
  if invoice is None:
    return error_response_from_code("MATCH_INVOICE_NOT_FOUND", ctx.log, request_id=ctx.request_id)

  # The duplicate warning is the POST's alone: it has a dialog of its own, and the rows stay worth showing beside a
  # bank row that may be this payment. Force past it here books nothing.
  planned = await settle_supplier_payment.plan_supplier_settlement(
    OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log),
    invoice,
    {
      "amount": query["amount"],
      "amount_sek": amount_sek,
      "payment_date": query.get("payment_date"),
      "payment_account": query.get("payment_account"),
      "force": True,
    },
  )
  if not planned.ok:
    return agent.session_failure_response(planned, ctx.log, ctx.request_id)
  plan: settle_supplier_payment.SupplierSettlementPlan = planned.data

  si = plan["invoice"]
  supplier: dict[str, Any] = si.get("supplier") or {}
  clearing_sek: Any = None
  if plan["use_cash_entry"]:
    # The same pure builder createSupplierInvoiceCashEntry books from, with the POST's inputs: a SEK invoice with
    # display-only öresavrundning previews the whole-krona payment and the 3740 residual the POST will book (#2852).
    try:
      built = entries.build_supplier_invoice_cash_lines(
        si,
        si.get("items") or [],
        supplier.get("supplier_type") or "swedish_business",
        {
          "supplierName": supplier.get("name"),
          "paymentAccount": plan["payment_account"],
          "settledBankSek": amount_sek,
          "chartVatTreatments": await chart_vat_treatments.fetch_chart_vat_treatments(ctx.session, ctx.company_id) if si.get("reverse_charge") else None,
        },
      )
    except Exception as err:
      # The POST's refusal of a foreign invoice with no usable rate, instead of previewing 1 EUR as 1 kr.
      if getattr(err, "code", None) == "SI_FX_RATE_MISSING":
        return error_response_from_code("SI_FX_RATE_MISSING", ctx.log, request_id=ctx.request_id, details={"invoice_currency": invoice.get("currency")})
      raise
    paid_sek: Any = built["bankSek"]
  else:
    # Clearing: Dr 2440 / Cr the payment account, the invoice's dimensions on both legs, in the SEK the plan resolved
    # (the invoice-currency amount was once previewed and booked as kronor, #2955).
    built = entries.build_supplier_invoice_payment_lines(
      si,
      {
        "paymentAmount": plan["clearing_sek"],
        "exchangeRateDifference": plan["exchange_rate_difference"],
        "supplierName": supplier.get("name"),
        "paymentAccount": plan["payment_account"],
      },
    )
    clearing_sek = plan["clearing_sek"]
    paid_sek = round_ore_double(to_double(clearing_sek) - to_double(plan["exchange_rate_difference"] or 0))

  registration = plan["registration"]
  payload: dict[str, Any] = {
    "entry_type": "cash" if plan["use_cash_entry"] else "clearing",
    "lines": [_preview_line(line) for line in built["lines"]],
    "invoice_already_booked": plan["invoice_already_booked"],
    "accounting_method": plan["accounting_method"],
    # The registration verifikat the POST books before the payment, or null.
    "books_registration_first": registration["required"],
    "registration_entry": registration["entry"] if registration["required"] else None,
    # The amount is in the invoice's currency; every line is SEK.
    "currency": invoice.get("currency"),
    "clearing_sek": clearing_sek,
    "paid_sek": paid_sek,
  }
  # The settled invoice's bag, for a row the user adds while editing (absent when untagged).
  document_dimensions = coerce_dimensions_bag(invoice.get("default_dimensions"))
  if document_dimensions is not None:
    payload["document_dimensions"] = document_dimensions
  return JSONResponse(pg_value(payload))
