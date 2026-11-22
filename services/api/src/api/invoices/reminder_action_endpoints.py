"""The public reminder action endpoint (src/app/api/invoices/reminders/action/route.ts, invoicing.api.02), registered
on the invoices router. It feeds /invoice-action/[token], an unauthenticated page: the reminder's action_token (32
random bytes, hex) is the credential, as the TS's service-role client read it.

  GET  /invoices/reminders/action?token=   what the customer owes on the reminder, per currency
  POST /invoices/reminders/action          the customer's answer (marked_paid | disputed), once per token

The statutory påminnelseavgift (Lag 1981:739) is a krona amount booked 1510/3990 in SEK: it is never relabelled as
the invoice currency nor summed into a foreign-currency total (calculate_reminder_amounts).
"""

from datetime import UTC, datetime
from typing import Any

import structlog
from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.common.js_json import json_parse
from api.companies.branding import resolve_brand_for_company
from api.invoices.endpoints import router
from api.invoices.rows import select_one
from api.mailer.reminder_templates import REMINDER_FEE_CURRENCY, calculate_reminder_amounts
from api.money import to_double
from api.postgres import DBSession

log = structlog.get_logger("invoice-reminder-action")


def _number(value: Any) -> Any:
  """Number(x) of a numeric column as the JSON number it was."""
  return to_double(value) if value is not None else 0


@router.post("/invoices/reminders/action", summary="Record a customer's answer to a reminder", response_model=None)
async def respond_to_reminder(request: Request, session: DBSession) -> Response:
  try:
    body = json_parse(await request.body())
    if body is None:
      # `const { token, action } = body` throws on a null body: the outer catch answers 500.
      raise TypeError("Cannot destructure property 'token' of null")
    token = body.get("token") if isinstance(body, dict) else None
    action = body.get("action") if isinstance(body, dict) else None

    if not token:
      return JSONResponse({"error": "Token saknas"}, status_code=400)
    if not action or action not in ("marked_paid", "disputed"):
      return JSONResponse({"error": "Ogiltig åtgärd"}, status_code=400)

    try:
      async with session.begin_nested():
        reminder = await select_one(
          session,
          """
            SELECT r.*, (SELECT jsonb_build_object('id', i.id, 'invoice_number', i.invoice_number, 'status', i.status, 'user_id', i.user_id)
                           FROM invoices i WHERE i.id = r.invoice_id) AS invoice
              FROM invoice_reminders r WHERE r.action_token = :t
          """,
          {"t": str(token)},
        )
    except DBAPIError:
      reminder = None
    if reminder is None:
      return JSONResponse({"error": "Ogiltig eller utgången länk"}, status_code=404)

    if reminder.get("action_token_used"):
      return JSONResponse({"error": "Denna länk har redan använts"}, status_code=400)

    try:
      async with session.begin_nested():
        await session.execute(
          text("UPDATE invoice_reminders SET response_type = :a, response_at = :now, action_token_used = true WHERE id = CAST(:id AS uuid)"),
          {"a": action, "now": datetime.now(UTC), "id": str(reminder["id"])},
        )
    except DBAPIError as e:
      log.error("Failed to update reminder", error=repr(e))  # noqa: TRY400 - console.error of the error, as the TS did
      return JSONResponse({"error": "Kunde inte spara ditt svar"}, status_code=500)

    invoice = reminder.get("invoice") or {}
    log.info(f"Customer responded to invoice {invoice.get('invoice_number')}: {action}")

    message = (
      "Tack! Vi har noterat att du har betalat fakturan." if action == "marked_paid" else "Tack! Vi har noterat din invändning och kommer att kontakta dig."
    )
    return JSONResponse({"success": True, "message": message})
  except Exception as e:
    log.error("Action handler error", error=repr(e))  # noqa: TRY400 - console.error of the error, as the TS did
    return JSONResponse({"error": "Ett fel uppstod"}, status_code=500)


@router.get("/invoices/reminders/action", summary="The reminder behind a public action link", response_model=None)
async def get_reminder_action(request: Request, session: DBSession) -> Response:
  token = request.query_params.get("token")
  if not token:
    return JSONResponse({"error": "Token saknas"}, status_code=400)

  try:
    async with session.begin_nested():
      reminder = await select_one(
        session,
        """
          SELECT r.id, r.company_id, r.reminder_level, r.sent_at, r.response_type, r.action_token_used, r.interest_amount,
                 r.interest_rate, r.interest_from_date, r.interest_days, r.reminder_fee,
                 (SELECT jsonb_build_object(
                    'id', i.id, 'invoice_number', i.invoice_number, 'invoice_date', i.invoice_date, 'due_date', i.due_date,
                    'total', i.total, 'currency', i.currency, 'status', i.status,
                    'customer', (SELECT jsonb_build_object('name', cu.name) FROM customers cu WHERE cu.id = i.customer_id))
                    FROM invoices i WHERE i.id = r.invoice_id) AS invoice
            FROM invoice_reminders r WHERE r.action_token = :t
        """,
        {"t": token},
      )
  except DBAPIError:
    reminder = None
  if reminder is None:
    return JSONResponse({"error": "Ogiltig eller utgången länk"}, status_code=404)

  # Don't expose sensitive data, just what the public page needs.
  invoice = reminder.get("invoice")
  if not invoice:
    return JSONResponse({"error": "Faktura hittades inte"}, status_code=404)
  customer = invoice.get("customer")

  interest_amount = _number(reminder.get("interest_amount"))
  reminder_fee = _number(reminder.get("reminder_fee"))
  # The invoice total and the dröjsmålsränta are in the invoice currency; the påminnelseavgift is a statutory SEK
  # amount: split per currency instead of summed into one scalar.
  amounts = calculate_reminder_amounts(
    invoice_total=_number(invoice.get("total")), interest_amount=interest_amount, reminder_fee=reminder_fee, currency=invoice.get("currency")
  )

  # Brand of the COMPANY the invoice concerns (WL-13): None keeps today's page.
  brand = await resolve_brand_for_company(reminder["company_id"], session=session) if reminder.get("company_id") else None

  payload: dict[str, Any] = {
    "invoiceNumber": invoice.get("invoice_number"),
    "invoiceDate": invoice.get("invoice_date"),
    "dueDate": invoice.get("due_date"),
    "total": invoice.get("total"),
    "currency": invoice.get("currency"),
    "customerName": customer.get("name") if customer else None,
    "reminderLevel": reminder.get("reminder_level"),
    "alreadyResponded": reminder.get("action_token_used"),
    "previousResponse": reminder.get("response_type"),
    "interestAmount": interest_amount,
    "interestRate": to_double(reminder["interest_rate"]) if reminder.get("interest_rate") is not None else 0,
    "interestFromDate": reminder.get("interest_from_date"),
    "interestDays": reminder.get("interest_days"),
    "reminderFee": reminder_fee,
    "reminderFeeCurrency": REMINDER_FEE_CURRENCY,
    "totalDue": to_double(amounts.total_due),
    "feeDueSeparately": to_double(amounts.fee_due_separately),
    "brand": {"appName": brand.app_name, "logoUrl": brand.logo_url, "brandColor": brand.brand_color} if brand else None,
  }
  if not customer:
    # customer?.name is undefined: JSON.stringify leaves the key out.
    del payload["customerName"]
  return JSONResponse(jsonable_encoder(payload))
