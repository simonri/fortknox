"""The browser reads of Accounted's invoice editor (src/components/invoices/InvoiceEditor.tsx, invoicing.web.04), which
ran through supabase-js on the company's rows, and the voucher its send confirm proposed in the browser. Fortknox-only
routes (no routes.csv rows), scoped to the active company as the RLS policies scoped the reads:

  GET  /invoices/count                     `invoices.select('id', { count: 'exact', head: true }).eq('company_id', ...)`:
                                           `{data: {count}}`, the first-invoice detection
  GET  /invoices/deduction-history         fetchAllRows over `invoices.select('id, currency, exchange_rate, paid_at,
                                           invoice_date, invoice_items(deduction_type, deduction_amount)')` for one
                                           customer: document_type 'invoice', no credited_invoice_id, status not draft,
                                           cancelled or credited, deduction_total > 0, ordered by id
  POST /invoices/editor/voucher-preview    proposeDraftSendLines (lib/invoices/editor/voucher-preview.ts) over the form's
                                           rows, with draftAccrualEntryDates: `{data: FormLine[], accrual_dates}`
  POST /invoices/editor/cash-voucher-preview
                                           proposeDraftCashLines (same file), the kontantfaktura confirm's verifikat:
                                           `{data: [{account_number, debit_amount, credit_amount}]}`
  GET /invoices/paid-at-issue-accounts     Accounted's own route (src/app/api/invoices/paid-at-issue-accounts/route.ts),
                                           what the kontantfaktura confirm offers
  POST /invoices/payment-proposal          proposePaymentLines (lib/bookkeeping/propose-payment-lines.ts), the rows the
                                           mark-paid dialog (PaymentBookingDialog, invoicing.web.05) pre-fills:
                                           `{data: FormLine[]}`
  POST /invoices/send-proposal             proposeSendLines (lib/bookkeeping/propose-send-lines.ts), the verifikat
                                           SendInvoiceDialog (invoicing.web.06) previews and lets the user edit for a
                                           saved invoice or credit note: `{data: FormLine[]}`
  GET /invoices/{id}/deduction-share-booked
                                           getDeductionShareBookedByPayout (lib/invoices/rot-rut-payout-recognition.ts),
                                           which SendInvoiceDialog ran in the browser for a kontantmetod ROT/RUT credit
                                           note, on the invoice it credits: `{data: {booked_sek}}`
  POST /invoices/editor/credit-note-voucher-preview
                                           proposeCreditNoteSendLines (lib/invoices/editor/voucher-preview.ts), the
                                           reversal the credit page's confirm (CreditNoteEditor, invoicing.web.06)
                                           shows: `{data: FormLine[]}`

The prior-year ceiling sums stay in the browser, as the editor summed them; numerics are JSON numbers, as PostgREST
carried them. A failed read answers 500 with the error (the editor reads it as no count or no prior context).
"""

from typing import Any

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.requests import Request
from starlette.responses import Response

from api.bookkeeping.invoice_lines import InvoiceFxRateMissingError
from api.bookkeeping.propose_payment_lines import propose_payment_lines
from api.bookkeeping.propose_send_lines import propose_send_lines
from api.bookkeeping.rows import pg_row
from api.common.api_schemas._shared import IsoDate, Uuid
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.http import PRIVATE_NO_STORE_HEADERS
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_query
from api.common.zod import OMIT, ZodModel, zod_output
from api.invoices.editor_voucher_preview import draft_accrual_entry_dates, propose_credit_note_send_lines, propose_draft_cash_lines, propose_draft_send_lines

# The routes register on the invoices router (api.py imports this module; the OpenAPI checks read endpoints.py).
from api.invoices.endpoints import router
from api.invoices.paid_at_issue_accounts import load_paid_at_issue_provider_accounts, paid_at_issue_order_account
from api.invoices.rot_rut_payout_recognition import get_deduction_share_booked_by_payout
from api.invoices.rows import select_one


class PaidAtIssueAccountsQuerySchema(ZodModel):
  invoice_id: Uuid = OMIT


class DeductionShareBookedQuerySchema(ZodModel):
  credit_date: IsoDate


_COUNT_SQL = "SELECT count(*) FROM invoices WHERE company_id = CAST(:c AS uuid)"

_DEDUCTION_HISTORY_SQL = """
  SELECT i.id, i.currency, i.exchange_rate, i.paid_at, i.invoice_date,
    COALESCE((
      SELECT json_agg(json_build_object('deduction_type', ii.deduction_type, 'deduction_amount', ii.deduction_amount)
                      ORDER BY ii.sort_order, ii.id)
      FROM invoice_items ii WHERE ii.invoice_id = i.id
    ), '[]'::json) AS invoice_items
  FROM invoices i
  WHERE i.company_id = CAST(:c AS uuid)
    AND i.customer_id = CAST(:customer AS uuid)
    AND i.document_type = 'invoice'
    AND i.credited_invoice_id IS NULL
    AND i.status NOT IN ('draft', 'cancelled', 'credited')
    AND i.deduction_total > 0
  ORDER BY i.id
"""

_VOUCHER_PREVIEW_KEYS = ("invoiceDate", "currency", "vatTreatment", "vatRegistered", "defaultVatRate", "items", "entityType")
_PAYMENT_PROPOSAL_INVOICE_KEYS = ("total", "currency")
_SEND_PROPOSAL_INVOICE_KEYS = ("total", "subtotal", "vat_amount", "currency")
_CREDIT_PREVIEW_ORIGINAL_KEYS = ("total", "subtotal", "vat_amount", "currency")


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code, headers=PRIVATE_NO_STORE_HEADERS)


async def _voucher_input(request: Request) -> dict[str, Any] | None:
  """The DraftVoucherInput body, or None when it is not one."""
  try:
    body = await request.json()
  except ValueError:
    return None
  if not isinstance(body, dict) or any(key not in body for key in _VOUCHER_PREVIEW_KEYS) or not isinstance(body["items"], list):
    return None
  return body


@router.get("/invoices/count", summary="How many invoices the company has (the editor's first-invoice check)", response_model=None)
@with_route_context("invoice.count")
async def count_invoices(ctx: RouteContext) -> Response:
  """`{data: {count}}`: every invoices row of the active company, drafts and every document type included."""
  try:
    async with ctx.session.begin_nested():
      count = (await ctx.session.execute(text(_COUNT_SQL), {"c": str(ctx.company_id)})).scalar_one()
  except DBAPIError as e:
    return _json({"error": get_error_message(e)}, 500)
  return _json({"data": {"count": count}})


@router.get(
  "/invoices/deduction-history",
  summary="A customer's issued ROT/RUT/grön teknik invoices (the editor's yearly ceiling)",
  response_model=None,
)
@with_route_context("invoice.deduction_history")
async def list_deduction_history(ctx: RouteContext, customer_id: str) -> Response:
  """`{data: [{id, currency, exchange_rate, paid_at, invoice_date, invoice_items: [{deduction_type,
  deduction_amount}]}]}`, ordered by id. A customer id that is not a uuid answers 500, as PostgREST refused the cast."""
  try:
    async with ctx.session.begin_nested():
      rows = (await ctx.session.execute(text(_DEDUCTION_HISTORY_SQL), {"c": str(ctx.company_id), "customer": customer_id})).mappings().all()
  except DBAPIError as e:
    return _json({"error": get_error_message(e)}, 500)
  return _json({"data": [pg_row(r) for r in rows]})


@router.get("/invoices/paid-at-issue-accounts", summary="The accounts a kontantfaktura may be paid to, and its default", response_model=None)
@with_route_context("invoice.paid_at_issue_accounts")
async def get_paid_at_issue_accounts(request: Request, ctx: RouteContext) -> Response:
  """What the kontantfaktura confirm offers (crm#2323, crm#2324): provider_accounts, the accounts the company's webshop
  stores book a payment method to, which a kontantfaktura may be paid to besides 19xx and 1686; and order_account, for
  an invoice made from a paid webshop order, the account that order's store books its payment method to (the confirm's
  default), else null."""
  try:
    query = validate_query(request.query_params, PaidAtIssueAccountsQuerySchema, log=ctx.log, operation="invoice.paid_at_issue_accounts")
  except ValidationFailed as failed:
    return failed.response
  invoice_id = zod_output(query).get("invoice_id")
  try:
    async with ctx.session.begin_nested():
      provider_accounts = await load_paid_at_issue_provider_accounts(ctx.session, ctx.company_id)
      order_account = await paid_at_issue_order_account(ctx.session, ctx.company_id, invoice_id) if invoice_id else None
  except DBAPIError as e:
    ctx.log.exception("paid-at-issue accounts load failed", error=repr(e))
    return error_response(e, ctx.log, request_id=ctx.request_id)
  return _json({"data": {"provider_accounts": provider_accounts, "order_account": order_account}})


@router.post(
  "/invoices/editor/voucher-preview",
  summary="The verifikation the invoice editor's send confirm proposes for the form's rows",
  response_model=None,
)
@with_route_context("invoice.editor_voucher_preview")
async def preview_editor_voucher(request: Request, ctx: RouteContext) -> Response:
  """`{data: FormLine[], accrual_dates: string[]}` (proposeDraftSendLines and draftAccrualEntryDates): both [] for a
  foreign currency or no priced rows. The body is the DraftVoucherInput the editor built: {invoiceNumber, invoiceDate,
  currency, vatTreatment, vatRegistered, defaultVatRate, items, defaultDimensions?, entityType}; a body without those
  fields answers 400."""
  body = await _voucher_input(request)
  if body is None:
    return _json({"error": "Ogiltig förfrågan"}, 400)
  try:
    return _json({"data": propose_draft_send_lines(body), "accrual_dates": draft_accrual_entry_dates(body)})
  except ValueError:
    return _json({"error": "Ogiltig förfrågan"}, 400)


@router.post(
  "/invoices/editor/cash-voucher-preview",
  summary="The one verifikation a kontantfaktura books, for the form's rows",
  response_model=None,
)
@with_route_context("invoice.editor_cash_voucher_preview")
async def preview_editor_cash_voucher(request: Request, ctx: RouteContext) -> Response:
  """`{data: [{account_number, debit_amount, credit_amount}]}` (proposeDraftCashLines): [] for a foreign currency or no
  priced rows. The body is the DraftVoucherInput plus {settlementAccountNumber, deferDeductionShare}; a body without
  those fields answers 400."""
  body = await _voucher_input(request)
  account = body.get("settlementAccountNumber") if body is not None else None
  if body is None or not isinstance(account, str) or not account:
    return _json({"error": "Ogiltig förfrågan"}, 400)
  return _json({"data": propose_draft_cash_lines(body, account, defer_deduction_share=body.get("deferDeductionShare") is True)})


@router.post(
  "/invoices/payment-proposal",
  summary="The verifikation rows the mark-paid dialog proposes for an invoice's payment",
  response_model=None,
)
@with_route_context("invoice.payment_proposal")
async def propose_invoice_payment(request: Request, ctx: RouteContext) -> Response:
  """`{data: FormLine[]}` (proposePaymentLines). The body is the ProposePaymentLinesInput the dialog built: {invoice,
  accountingMethod: 'accrual'|'cash', entityType, paymentAccount, companyOreRounding?}; a body without those fields
  answers 400. A foreign-currency invoice with no rate answers the INVOICE_FX_RATE_MISSING envelope: the dialog's init
  caught that throw and toasted its sentence."""
  try:
    body = await request.json()
  except ValueError:
    body = None
  invoice = body.get("invoice") if isinstance(body, dict) else None
  if (
    not isinstance(body, dict)
    or not isinstance(invoice, dict)
    or any(key not in invoice for key in _PAYMENT_PROPOSAL_INVOICE_KEYS)
    or body.get("accountingMethod") not in ("accrual", "cash")
    or not isinstance(body.get("entityType"), str)
    or not isinstance(body.get("paymentAccount"), str)
    or not body["paymentAccount"]
  ):
    return _json({"error": "Ogiltig förfrågan"}, 400)
  try:
    lines = propose_payment_lines(body)
  except InvoiceFxRateMissingError as e:
    return error_response(e, ctx.log, request_id=ctx.request_id)
  return _json({"data": lines})


@router.post(
  "/invoices/send-proposal",
  summary="The verifikat rows the send dialog proposes for a saved invoice or credit note",
  response_model=None,
)
@with_route_context("invoice.send_proposal")
async def propose_invoice_send(request: Request, ctx: RouteContext) -> Response:
  """`{data: FormLine[]}` (proposeSendLines): the registration rows of an invoice, or for a credit note
  (credited_invoice_id set) the reversal. The body is the TS's ProposeSendLinesInput: {invoice (the row with its
  items), entityType, deductionBookedSek?}; a body without the first two answers 400. A foreign invoice with no SEK source proposes [] (the
  dialog hides the preview, the send is refused), as the TS caught InvoiceFxRateMissingError."""
  try:
    body = await request.json()
  except ValueError:
    body = None
  invoice = body.get("invoice") if isinstance(body, dict) else None
  if (
    not isinstance(body, dict)
    or not isinstance(invoice, dict)
    or any(key not in invoice for key in _SEND_PROPOSAL_INVOICE_KEYS)
    or not isinstance(invoice.get("items", []), list)
    or not isinstance(body.get("entityType"), str)
  ):
    return _json({"error": "Ogiltig förfrågan"}, 400)
  return _json({"data": propose_send_lines(body)})


@router.get(
  "/invoices/{invoice_id}/deduction-share-booked",
  summary="What the ledger holds of Skatteverket's share when a kontantmetod ROT/RUT invoice is credited",
  response_model=None,
)
@with_route_context("invoice.deduction_share_booked")
async def get_deduction_share_booked(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  """`{data: {booked_sek}}` for a credit note dated `credit_date`: 0 before any payout, the kronor its payout booked
  after one, null when the credit reverses the whole share or the split cannot be told (issueCreditNote then refuses).
  The caller knows the company is on kontantmetoden. 404 for an invoice the company does not have."""
  try:
    query = validate_query(request.query_params, DeductionShareBookedQuerySchema, log=ctx.log, operation="invoice.deduction_share_booked")
  except ValidationFailed as failed:
    return failed.response
  try:
    async with ctx.session.begin_nested():
      invoice = await select_one(
        ctx.session,
        "SELECT id, journal_entry_id FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        {"id": invoice_id, "c": ctx.company_id},
      )
      if not invoice:
        return error_response_from_code("INVOICE_NOT_FOUND", ctx.log, request_id=ctx.request_id)
      state = await get_deduction_share_booked_by_payout(ctx.session, ctx.company_id, invoice, zod_output(query)["credit_date"])
  except DBAPIError as e:
    ctx.log.exception("deduction share read failed", error=repr(e))
    return error_response(e, ctx.log, request_id=ctx.request_id)
  return _json({"data": {"booked_sek": state.booked_sek}})


@router.post(
  "/invoices/editor/credit-note-voucher-preview",
  summary="The reversal the credit page's confirm shows for the credit note of an issued invoice",
  response_model=None,
)
@with_route_context("invoice.credit_note_voucher_preview")
async def preview_credit_note_voucher(request: Request, ctx: RouteContext) -> Response:
  """`{data: FormLine[]}` (proposeCreditNoteSendLines): [] when the reversal cannot be stated in kronor before the
  credit note exists (a foreign original without its rate) or the original has no number. The body is {original (the
  invoice row with its items), entityType, today}; a body without those fields answers 400."""
  try:
    body = await request.json()
  except ValueError:
    body = None
  original = body.get("original") if isinstance(body, dict) else None
  if (
    not isinstance(body, dict)
    or not isinstance(original, dict)
    or any(key not in original for key in _CREDIT_PREVIEW_ORIGINAL_KEYS)
    or not isinstance(original.get("items"), list)
    or not isinstance(body.get("entityType"), str)
    or not isinstance(body.get("today"), str)
  ):
    return _json({"error": "Ogiltig förfrågan"}, 400)
  return _json({"data": propose_credit_note_send_lines(original, {"entityType": body["entityType"], "today": body["today"]})})
