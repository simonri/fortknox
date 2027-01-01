"""The approvals that write a register (customers, articles, suppliers, dimensions, schedules, kundorder), and the one that runs an operation of
api.operations (from src/lib/pending-operations/commit.ts). Each hands the re-parsed params to the service the dashboard uses."""

from datetime import UTC, date, datetime, time
from typing import Any

from sqlalchemy.exc import DBAPIError

from api.agent.pending.commit.results import Approval, ExecutorResult, log, message_sv, parse_staged, read_row, registry_refusal, thrown_message
from api.agent.pending.schemas.dimension_value import CreateDimensionValueParamsSchema
from api.agent.pending.schemas.recurring_schedule import CreateRecurringScheduleParamsSchema, UpdateRecurringScheduleParamsSchema
from api.agent.pending.schemas.retag_line_dimensions import RetagLineDimensionsParamsSchema
from api.agent.pending.schemas.sales_order import (
  CreateInvoiceFromSalesOrderParamsSchema,
  CreateSalesOrderParamsSchema,
  RegisterSalesOrderDeliveryParamsSchema,
  TransitionSalesOrderParamsSchema,
)
from api.arkiv.facts.propose import ProposeFactRefusal, commit_arkiv_propose_fact
from api.articles.commands import create_article, update_article
from api.bookkeeping.service import ACCOUNTS_NOT_IN_CHART, AccountsNotInChartError
from api.common.api_schemas.invoices import CreateArticleSchema, UpdateArticleSchema
from api.common.api_schemas.parties import CreateCustomerSchema, CreateSupplierSchema, UpdateCustomerSchema
from api.common.invariants.uuid import is_uuid
from api.common.js_error import is_number
from api.common.zod import zod_output
from api.customers.commands import NOT_SUPPLIED, PERSONAL_NUMBER_CIPHERTEXT_RE, create_customer, update_customer
from api.customers.record import to_customer_record
from api.dimensions.ensure import EnsureDimensionsError, ensure_company_dimensions
from api.dimensions.registry_service import create_dimension_value
from api.dimensions.retag_service import every_retag_refused, partial_retag_warning, retag_lines
from api.events.bus import event_bus
from api.events.types import InvoiceCreated, event
from api.invoices.apply_recurring_schedule_update import apply_recurring_schedule_update
from api.invoices.insert_row import insert_returning, insert_rows
from api.invoices.recurring_placeholders import period_placeholder_problem
from api.invoices.recurring_run_date import get_stockholm_date_hour, run_date_matches_day_of_month
from api.invoices.recurring_schedule_items import RECURRING_ARTICLE_INVALID_MESSAGE, find_foreign_recurring_article_ids, to_recurring_schedule_item_row
from api.invoices.recurring_schedule_service import compute_initial_run_date, compute_next_run_date, roll_next_run_date_forward
from api.invoices.rows import select_invoice_with_customer_and_items
from api.operations.types import Operation, OperationContext
from api.reconciliation import db
from api.sales_orders.create_invoice import create_invoice_from_sales_order
from api.sales_orders.register_delivery import register_sales_order_delivery
from api.sales_orders.result import ServiceResult
from api.sales_orders.transitions import transition_sales_order
from api.sales_orders.write import create_sales_order
from api.suppliers.commands import create_supplier

_NO_CUSTOMER_EMAIL = "Customer has no email address: automatic sending requires one"


def now_utc() -> datetime:
  """`new Date()`; tests pin it."""
  return datetime.now(UTC)


def _context(approval: Approval, operation: str, *, pending: bool = False) -> OperationContext:
  return OperationContext(
    session=approval.session,
    company_id=approval.company_id,
    user_id=approval.user_id,
    log=log.bind(operation=operation),
    pending_operation_id=approval.operation["id"] if pending else None,
  )


async def commit_registered_operation(operation: Operation, approval: Approval) -> ExecutorResult:
  """commitRegisteredOperation: an operation of the registry, its staged input validated again and run for real."""
  upgrade = operation.mcp.stage.upgrade_params if operation.mcp and operation.mcp.stage else None
  parsed, refused = parse_staged(operation.input, upgrade(approval.params) if upgrade else approval.params)
  if refused:
    return refused
  outcome = await operation.run(_context(approval, operation.id, pending=True), zod_output(parsed), dry_run=False)
  if not outcome.ok:
    if outcome.error:
      raise outcome.error
    code = outcome.code or "UNKNOWN_ERROR"
    refusal = registry_refusal(code)
    # Never an empty string: an empty error reads as success downstream. Swedish first: the approver reads it.
    refusal["error"] = outcome.message_sv or refusal["error"] or code
    # What the refusal names, its own English and its next step are kept: the agent that staged the write reads its way forward there.
    if outcome.details or outcome.message_en or outcome.remediation:
      refusal["data"] = {
        **(outcome.details or {}),
        **({"message_en": outcome.message_en} if outcome.message_sv and outcome.message_en else {}),
        **({"remediation": outcome.remediation} if outcome.remediation else {}),
      }
    if outcome.partial_posted_ids:
      refusal["partialPostedIds"] = outcome.partial_posted_ids
    return refusal
  if outcome.dry_run:
    return {"data": outcome.preview}
  data = outcome.data
  # The warnings the write answers at approval are kept beside its data, unless that is no object or carries warnings of its own.
  if not outcome.warnings or not isinstance(data, dict) or "warnings" in data:
    return {"data": data}
  return {"data": {**data, "warnings": outcome.warnings}}


def _register_failure(outcome: Any) -> ExecutorResult:
  """registerCommandFailure: a register command's refusal, in the register's own codes. A posting account that is merely not activated raises, so
  the operation stays pending and the approver can activate it and approve again."""
  if outcome.code == ACCOUNTS_NOT_IN_CHART:
    raise AccountsNotInChartError(list((outcome.details or {}).get("account_numbers") or []))
  refusal = registry_refusal(outcome.code, status=500)
  if outcome.message_sv is not None:
    refusal["error"] = outcome.message_sv
  return refusal


# ── Customers ────────────────────────────────────────────────────────────────────────────────────────────────


def _ciphertext_refusal(value: Any) -> ExecutorResult | None:
  """A staged ciphertext is absent, null (a clear) or the stored shape, nothing else."""
  if value is None or (isinstance(value, str) and PERSONAL_NUMBER_CIPHERTEXT_RE.search(value)):
    return None
  return {"error": "Invalid personal_number_encrypted: Invalid encrypted personal number", "status": 400}


async def commit_create_customer(approval: Approval) -> ExecutorResult:
  """The staged params in the shape CreateCustomerSchema reads: operations staged before the tool shared the dashboard's schema carry `address`
  and `payment_terms`, and null for every unset field. The personnummer travels only as ciphertext."""
  staged = dict(approval.params)
  ciphertext, address, payment_terms = staged.pop("personal_number_encrypted", None), staged.pop("address", None), staged.pop("payment_terms", None)
  input_ = {key: value for key, value in staged.items() if value is not None}
  if "address_line1" not in input_ and isinstance(address, str) and address:
    input_["address_line1"] = address
  if "default_payment_terms" not in input_ and is_number(payment_terms):
    input_["default_payment_terms"] = payment_terms
  if refused := _ciphertext_refusal(ciphertext):
    return refused
  parsed, refused = parse_staged(CreateCustomerSchema, input_, code=None)
  if refused:
    return refused
  outcome = await create_customer(_context(approval, "create_customer"), zod_output(parsed), personal_number_ciphertext=ciphertext)
  return {"data": {"customer_id": outcome.data["id"]}} if outcome.ok else _register_failure(outcome)


class _StrictUpdateCustomerSchema(UpdateCustomerSchema):
  """A staged change carries only the register's own fields (ASVS V4.5)."""

  model_config = {"extra": "forbid"}


async def commit_update_customer(approval: Approval) -> ExecutorResult:
  customer_id, changes = approval.params.get("customer_id"), approval.params.get("changes")
  if not isinstance(customer_id, str) or not is_uuid(customer_id):
    return {"error": "Invalid customer_id: expected a UUID", "status": 400}
  if not isinstance(changes, dict):
    return {"error": "Invalid changes: expected an object", "status": 400}
  fields = dict(changes)
  ciphertext = fields.pop("personal_number_encrypted", NOT_SUPPLIED)
  if ciphertext is not NOT_SUPPLIED and (refused := _ciphertext_refusal(ciphertext)):
    return refused
  # The staged changes never hold a plaintext personnummer (staging-pii-guard).
  if "personal_number" in fields:
    return {"error": "Invalid changes.personal_number: not accepted here", "status": 400}
  parsed, refused = parse_staged(_StrictUpdateCustomerSchema, fields, code=None)
  if refused:
    return refused
  outcome = await update_customer(_context(approval, "update_customer"), customer_id, zod_output(parsed), personal_number_ciphertext=ciphertext)
  if not outcome.ok:
    return _register_failure(outcome)
  # The record gnubok_get_customer reads, already masked: result_data is kept on the operation and shown in the approval views.
  record = to_customer_record(outcome.data)
  id_, masked = record.pop("id"), record.pop("personal_number")
  return {"data": {"customer_id": id_, **record, "personal_number_masked": masked}}


# ── Recurring schedules ──────────────────────────────────────────────────────────────────────────────────────


async def _schedule_customer(approval: Approval, customer_id: Any, auto_send: bool) -> ExecutorResult | None:
  """The refusal of a customer that is not the company's, or that auto_send cannot reach."""
  customer, error = await read_row(
    approval.session, "SELECT id, email FROM customers WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": customer_id, "c": approval.company_id}
  )
  if error is not None:
    return {"error": thrown_message(error), "status": 500}
  if customer is None:
    return {"error": "Customer not found", "status": 404}
  return {"error": _NO_CUSTOMER_EMAIL, "status": 400} if auto_send and not customer["email"] else None


async def _foreign_articles(approval: Approval, items: list[dict[str, Any]]) -> ExecutorResult | None:
  try:
    invalid = await find_foreign_recurring_article_ids(approval.session, approval.company_id, items)
  except DBAPIError as error:
    return {"error": thrown_message(error), "status": 500}
  return {"error": RECURRING_ARTICLE_INVALID_MESSAGE, "status": 400} if invalid else None


async def commit_create_recurring_schedule(approval: Approval) -> ExecutorResult:
  parsed, refused = parse_staged(CreateRecurringScheduleParamsSchema, approval.params, code=None, root="")
  if refused:
    return refused
  given = zod_output(parsed)
  # auto_send without a customer email would silently become a monthly draft and a warning.
  if refused := await _schedule_customer(approval, given["customer_id"], given["auto_send"]):
    return refused
  # A start_date that turned stale between staging and approval is not refused: the cron rolls a missed date forward on the grid, so the
  # phase the user chose still holds.
  if "start_date" in given and not run_date_matches_day_of_month(given["start_date"], given["day_of_month"]):
    return {"error": "start_date must fall on day_of_month (clamped to the last day in shorter months)", "status": 400}
  if refused := await _foreign_articles(approval, given["items"]):
    return refused

  session = approval.session
  next_run_date = compute_initial_run_date(now_utc(), given["day_of_month"], given.get("start_date"))
  try:
    # One savepoint for the schedule and its lines: a schedule without lines makes every run of the cron fail.
    async with session.begin_nested():
      schedule = await insert_returning(
        session,
        "recurring_invoice_schedules",
        {
          "company_id": approval.company_id,
          "user_id": approval.user_id,
          **{name: given[name] for name in ("customer_id", "name", "day_of_month", "interval_months", "send_hour", "payment_terms_days", "currency")},
          **{name: given.get(name) for name in ("your_reference", "our_reference", "notes", "period_start")},
          "auto_send": given["auto_send"],
          "default_dimensions": given.get("default_dimensions") or {},
          "next_run_date": next_run_date,
          "status": "active",
        },
      )
      item_rows = [to_recurring_schedule_item_row(schedule["id"], item, index) for index, item in enumerate(given["items"])]
      await insert_rows(session, "recurring_invoice_schedule_items", item_rows)
  except DBAPIError as error:
    return {"error": thrown_message(error), "status": 500}
  return {
    "data": {
      "recurring_schedule_id": schedule["id"],
      **{name: given[name] for name in ("name", "customer_id", "day_of_month", "interval_months", "send_hour", "currency", "auto_send")},
      "status": "active",
      "next_run_date": next_run_date,
      "item_count": len(item_rows),
    }
  }


def _rolled_run_date(existing: dict[str, Any], today: date, day: int, interval: int) -> str:
  """The next strictly future occurrence. Monthly is anchored on today; an interval schedule rolls on its own month grid, so an edit or a
  reactivation cannot shift a quarterly schedule off its phase."""
  if interval != 1:
    return roll_next_run_date_forward(existing["next_run_date"], today, day, interval)
  rolled = compute_initial_run_date(datetime.combine(today, time(), UTC), day)
  return compute_next_run_date(today, day) if rolled == today.isoformat() else rolled


def _run_date_change(existing: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any] | ExecutorResult:
  """next_run_date of a change that reactivates the schedule, moves its day or states a date. Never today: an approval cannot trigger a send in
  the same hour. Every other edit leaves it alone, so an unrelated one never skips an imminent send."""
  reactivating = changes.get("status") == "active"
  if not reactivating and "day_of_month" not in changes and "next_run_date" not in changes:
    return {}
  row: dict[str, Any] = {}
  day = changes.get("day_of_month", existing["day_of_month"])
  interval = changes.get("interval_months") or existing["interval_months"] or 1
  today_stockholm, _ = get_stockholm_date_hour(now_utc())
  today = date.fromisoformat(today_stockholm)
  if "next_run_date" in changes:
    stated = changes["next_run_date"]
    if not run_date_matches_day_of_month(stated, day):
      return {"error": "next_run_date must fall on day_of_month (clamped to the last day in shorter months)", "status": 400}
    # A date that passed while the operation waited is rolled forward on its own grid, so the approved phase survives a slow approval.
    row["next_run_date"] = roll_next_run_date_forward(stated, today, day, interval) if stated <= today_stockholm else stated
  elif (reactivating and existing["next_run_date"] <= today_stockholm) or day != existing["day_of_month"]:
    row["next_run_date"] = _rolled_run_date(existing, today, day, interval)
  if reactivating:
    row["last_run_warning"] = None
  return row


async def commit_update_recurring_schedule(approval: Approval) -> ExecutorResult:
  parsed, refused = parse_staged(UpdateRecurringScheduleParamsSchema, approval.params, code=None, root="")
  if refused:
    return refused
  given = zod_output(parsed)
  schedule_id, changes = given["schedule_id"], given["changes"]
  items = changes.get("items")
  fields = {key: value for key, value in changes.items() if key != "items"}

  existing, error = await read_row(
    approval.session,
    """
    SELECT s.id, s.status, s.auto_send, s.customer_id, s.day_of_month, s.interval_months, s.next_run_date, s.notes, s.period_start,
           COALESCE((SELECT json_agg(it.description) FROM recurring_invoice_schedule_items it WHERE it.schedule_id = s.id), '[]'::json) AS descriptions
      FROM recurring_invoice_schedules s WHERE s.id = CAST(:id AS uuid) AND s.company_id = :c
    """,
    {"id": schedule_id, "c": approval.company_id},
  )
  if error is not None:
    return {"error": thrown_message(error), "status": 500}
  if existing is None:
    return {"error": "Recurring schedule not found", "status": 404}

  if items and (refused := await _foreign_articles(approval, items)):
    return refused
  problem = period_placeholder_problem(
    notes=fields.get("notes", existing["notes"]),
    item_descriptions=[item.get("description") for item in items] if items else existing["descriptions"],
    period_start=fields.get("period_start", existing["period_start"]),
  )
  if problem:
    return {"error": problem, "status": 400}
  if "customer_id" in changes or changes.get("auto_send") is True:
    auto_send = changes.get("auto_send", existing["auto_send"])
    if refused := await _schedule_customer(approval, changes.get("customer_id") or existing["customer_id"], auto_send):
      return refused

  run_date = _run_date_change(existing, changes)
  if "error" in run_date:
    return {"error": run_date["error"], "status": run_date["status"]}
  update_row = {**fields, **run_date}

  result = await apply_recurring_schedule_update(
    approval.session, schedule_id=schedule_id, company_id=approval.company_id, fields=update_row, items=items, log=log
  )
  if not result.ok:
    message = result.error["message"] if isinstance(result.error, dict) else thrown_message(result.error)
    if result.stage != "header" and not (result.items_restored and result.header_restored):
      log.error(
        "recurring schedule update left a partial state",
        error=message,
        scheduleId=schedule_id,
        companyId=str(approval.company_id),
        stage=result.stage,
        itemsRestored=result.items_restored,
        headerRestored=result.header_restored,
      )
      code = "INVOICE_RECURRING_UPDATE_PARTIAL"
      return {"error": f"{message_sv(code, 'Ändringen kunde inte slutföras.')} ({message})", "errorCode": code, "status": 500}
    return {"error": message, "status": 500}
  return {
    "data": {
      "recurring_schedule_id": schedule_id,
      "status": changes.get("status") or existing["status"],
      "updated_fields": list(update_row),
      "items_replaced": bool(items),
      **({"item_count": len(items)} if items else {}),
      **({"next_run_date": update_row["next_run_date"]} if "next_run_date" in update_row else {}),
    }
  }


# ── Articles, suppliers, facts ───────────────────────────────────────────────────────────────────────────────


async def commit_create_article(approval: Approval) -> ExecutorResult:
  parsed, refused = parse_staged(CreateArticleSchema, approval.params, code=None)
  if refused:
    return refused
  outcome = await create_article(_context(approval, "create_article"), zod_output(parsed))
  if not outcome.ok:
    return _register_failure(outcome)
  return {"data": {"article_id": outcome.data["id"], "article_number": outcome.data["article_number"]}}


async def commit_update_article(approval: Approval) -> ExecutorResult:
  changes = dict(approval.params)
  article_id = changes.pop("article_id", None)
  if not isinstance(article_id, str) or not is_uuid(article_id):
    return {"error": "Invalid article_id: expected a UUID", "status": 400}
  parsed, refused = parse_staged(UpdateArticleSchema, changes, code=None)
  if refused:
    return refused
  outcome = await update_article(_context(approval, "update_article"), article_id, zod_output(parsed))
  return {"data": {"article_id": outcome.data["id"]}} if outcome.ok else _register_failure(outcome)


async def commit_create_supplier(approval: Approval) -> ExecutorResult:
  parsed, refused = parse_staged(CreateSupplierSchema, approval.params, code=None)
  if refused:
    return refused
  outcome = await create_supplier(_context(approval, "create_supplier"), zod_output(parsed))
  if outcome.ok:
    return {"data": {"supplier_id": outcome.data["id"]}}
  refusal = registry_refusal(outcome.code or "UNKNOWN_ERROR", status=500)
  if outcome.message_sv is not None:
    refusal["error"] = outcome.message_sv
  return refusal


async def commit_arkiv_fact(approval: Approval) -> ExecutorResult:
  outcome = await commit_arkiv_propose_fact(approval.session, approval.user_id, approval.company_id, approval.params)
  return {"error": outcome.error, "status": outcome.status} if isinstance(outcome, ProposeFactRefusal) else {"data": outcome}


# ── Kundorder ────────────────────────────────────────────────────────────────────────────────────────────────


def sales_order_failure(failure: ServiceResult) -> ExecutorResult:
  """A coded failure keeps the service's details, so the approver sees WHICH line was refused; a raw database failure is a 500."""
  if failure.code:
    return registry_refusal(failure.code, data=failure.details)
  message = thrown_message(failure.db_error) if failure.db_error else None
  return {"error": message or message_sv("SALES_ORDER_CREATE_FAILED", "Kundordern kunde inte sparas."), "status": 500}


async def commit_create_sales_order(approval: Approval) -> ExecutorResult:
  parsed, refused = parse_staged(CreateSalesOrderParamsSchema, approval.params, code=None, root="")
  if refused:
    return refused
  result = await create_sales_order(approval.session, company_id=approval.company_id, user_id=approval.user_id, input_=zod_output(parsed))
  if not result.ok or result.order is None:
    return sales_order_failure(result)
  order = result.order
  return {"data": {"sales_order_id": order["id"], **{name: order[name] for name in ("order_number", "status", "total", "currency")}}}


async def commit_transition_sales_order(approval: Approval) -> ExecutorResult:
  parsed, refused = parse_staged(TransitionSalesOrderParamsSchema, approval.params, code=None, root="")
  if refused:
    return refused
  # The service re-reads the order, so one that moved between staging and approval answers SALES_ORDER_INVALID_STATE.
  result = await transition_sales_order(approval.session, company_id=approval.company_id, order_id=parsed.sales_order_id, action=parsed.action)
  if not result.ok or result.order is None:
    return sales_order_failure(result)
  order = result.order
  return {"data": {"sales_order_id": order["id"], "order_number": order["order_number"], "status": order["status"], "action": parsed.action}}


async def commit_register_sales_order_delivery(approval: Approval) -> ExecutorResult:
  parsed, refused = parse_staged(RegisterSalesOrderDeliveryParamsSchema, approval.params, code=None, root="")
  if refused:
    return refused
  input_ = zod_output(parsed)
  order_id = input_.pop("sales_order_id")
  result = await register_sales_order_delivery(approval.session, company_id=approval.company_id, order_id=order_id, input_=input_)
  if not result.ok or result.order is None:
    return sales_order_failure(result)
  order = result.order
  return {
    "data": {
      "sales_order_id": order["id"],
      **{name: order[name] for name in ("order_number", "status", "last_delivery_date")},
      "delivery_progress": order.get("delivery_progress"),
    }
  }


async def commit_create_invoice_from_sales_order(approval: Approval) -> ExecutorResult:
  """The service re-picks the lines against the CURRENT invoiced quantities, so a line invoiced elsewhere since staging is refused instead of
  billed twice."""
  parsed, refused = parse_staged(CreateInvoiceFromSalesOrderParamsSchema, approval.params, code=None, root="")
  if refused:
    return refused
  session, input_ = approval.session, zod_output(parsed)
  order_id = input_.pop("sales_order_id")
  result = await create_invoice_from_sales_order(session, company_id=approval.company_id, user_id=approval.user_id, order_id=order_id, input_=input_)
  if not result.ok or result.order is None:
    return sales_order_failure(result)
  invoice, order = result.extra["invoice"], result.order
  await emit_invoice_created(approval, invoice)
  return {
    "data": {
      "invoice_id": invoice["id"],
      # An unnumbered draft: the F-series number is assigned on send.
      "invoice_number": invoice.get("invoice_number"),
      "sales_order_id": order["id"],
      "order_number": order["order_number"],
      "order_status": order["status"],
      "invoicing_progress": order.get("invoicing_progress"),
      "total": invoice["total"],
      "currency": invoice["currency"],
    }
  }


async def emit_invoice_created(approval: Approval, invoice: dict[str, Any]) -> None:
  """invoice.created with the complete row. The draft exists, so a failing event never rejects the operation."""
  session = approval.session
  try:
    async with session.begin_nested():
      complete = await select_invoice_with_customer_and_items(session, str(invoice["id"]))
      await event_bus.emit(
        event(InvoiceCreated(invoice=complete or invoice, company_id=str(approval.company_id), user_id=str(approval.user_id))), session=session
      )
  except Exception as err:
    log.warning("invoice.created could not be emitted after an approval", invoiceId=str(invoice["id"]), error=thrown_message(err))


# ── Dimensions ───────────────────────────────────────────────────────────────────────────────────────────────


async def commit_create_dimension_value(approval: Approval) -> ExecutorResult:
  """A dimension value (SIE #OBJEKT). A code that is already there is a success (already_existed), so a raced or repeated approval never fails on
  it. Agents may propose new VALUES, never new dimensions: only the system's own (1 and 6) are seeded."""
  parsed, refused = parse_staged(CreateDimensionValueParamsSchema, approval.params, code=None, root="")
  if refused:
    return refused
  session, number = approval.session, int(parsed.sie_dim_no)
  if number in (1, 6):
    try:
      async with session.begin_nested():
        await ensure_company_dimensions(session, approval.company_id)
    except (EnsureDimensionsError, DBAPIError) as err:
      return {"error": f"Kunde inte skapa systemdimensionerna: {thrown_message(err)}", "status": 500}

  dimension, error = await read_row(
    session, "SELECT id, sie_dim_no, name FROM dimensions WHERE company_id = :c AND sie_dim_no = :n", {"c": approval.company_id, "n": number}
  )
  if error is not None:
    return {"error": thrown_message(error), "status": 500}
  if dimension is None:
    return {
      "error": f"Okänd dimension {number}. Endast registrerade dimensioner kan få nya värden "
      + "(1 = kostnadsställe och 6 = projekt skapas automatiskt; övriga skapas i registret).",
      "status": 400,
    }

  def answer(value: dict[str, Any], already_existed: bool) -> ExecutorResult:
    return {
      "data": {
        "dimension_value_id": value["id"],
        "sie_dim_no": dimension["sie_dim_no"],
        "dimension_name": dimension["name"],
        "code": value["code"],
        "name": value["name"],
        "is_active": value["is_active"],
        "already_existed": already_existed,
      }
    }

  outcome = await create_dimension_value(
    _context(approval, "create_dimension_value"),
    dimension["id"],
    {"code": parsed.code, "name": parsed.name, "start_date": parsed.start_date, "end_date": parsed.end_date},
  )
  if outcome.ok:
    return answer(outcome.data, False)
  if outcome.code == "DIMENSION_VALUE_DUPLICATE_CODE":
    existing = await db.guarded(
      session,
      lambda: db.one(
        session,
        "SELECT id, code, name, is_active FROM dimension_values WHERE company_id = :c AND dimension_id = CAST(:d AS uuid) AND code = :code",
        {"c": approval.company_id, "d": dimension["id"], "code": parsed.code},
      ),
      None,
    )
    if existing is None:
      return {"error": message_sv(outcome.code), "errorCode": outcome.code, "status": 500}
    return answer(existing, True)
  if outcome.code == "DIMENSION_VALUE_DATES_NOT_ALLOWED":
    return {
      "error": f'Start-/slutdatum är inte tillåtna på dimensionen "{dimension["name"]}" (nollställs årligen).',
      "errorCode": outcome.code,
      "status": 400,
    }
  refusal = registry_refusal(outcome.code or "UNKNOWN_ERROR", status=500)
  # Never an empty string: an empty error reads as success downstream.
  refusal["error"] = outcome.message_sv or (thrown_message(outcome.error) if outcome.error else "") or refusal["error"]
  return refusal


async def commit_retag_line_dimensions(approval: Approval) -> ExecutorResult:
  """Retag posted lines, each on its own: one refused line never undoes the ones already retagged, and only when every line fails does the
  operation fail. A partial result is said as one (crm#1908), and failed_by_reason counts every refusal past the 20 echoed."""
  parsed, refused = parse_staged(RetagLineDimensionsParamsSchema, approval.params, code=None, root="")
  if refused:
    return refused
  outcome = await retag_lines(_context(approval, "retag_line_dimensions"), parsed.line_ids, parsed.dimensions, parsed.mode, parsed.reason)
  # Reading the lines or their locks failed, before any write.
  if not outcome.ok:
    return {
      "error": "Verifikationsraderna eller deras periodlås kunde inte läsas, så ingenting taggades om. Åtgärden ligger kvar: godkänn den igen om en stund.",
      "status": 503,
      "returnToPending": True,
    }
  result = outcome.data
  failures = {"failed_count": len(result["failed"]), "failed_by_reason": result["failed_by_reason"], "failed": result["failed"][:20]}
  if all_refused := every_retag_refused(result):
    return {"error": all_refused["messageSv"], "errorCode": "DIMENSION_RETAG_FAILED", "status": 400, "data": failures}
  warning = partial_retag_warning(result)
  return {
    "data": {
      "outcome": result["outcome"],
      **({"warning": warning} if warning else {}),
      "retagged": result["retagged"],
      "unchanged": result["unchanged"],
      **failures,
      "mode": parsed.mode,
      "dimensions": parsed.dimensions,
      **({"filter_summary": parsed.filter_summary} if parsed.filter_summary else {}),
    }
  }
