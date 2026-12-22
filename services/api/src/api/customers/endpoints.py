"""Customer register routes (ports of src/app/api/customers/** and src/app/api/export/customers, parties.api.01):

  GET    /customers                        the roster: non-archived customers, Swedish name order, personnummer masked
  POST   /customers                        create a customer (VIES check for an EU business, non-blocking)
  GET    /customers/{id}                   one customer with its invoices
  PATCH  /customers/{id}                   sparse update with the personnummer, org-number and country rules
  DELETE /customers/{id}                   delete a customer nothing needs (delete guard, crm#263)
  GET    /customers/{id}/personal-number   the full personnummer behind the mask (writers only, logged)
  GET    /export/customers                 the register as xlsx (default) or csv (?format=csv)

Every read surface returns the personnummer as '********-1234' (or '********-????' when it cannot be decrypted); the
reveal route is the one drill-in. supabase-js leaves undefined keys out of the body, so writes carry only what the
request sent.
"""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common.api_schemas.parties import CreateCustomerSchema, UpdateCustomerSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.observability.redact import iso_string
from api.common.port_stub import PortStub
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.customers.default_payment_terms import resolve_default_payment_terms
from api.customers.delete_guard import check_customer_deletable
from api.customers.mask_personal_number import is_masked_personal_number, mask_customer_personal_number
from api.customers.personal_number_shape import (
  is_personal_number_org_number_disallowed,
  normalize_rerouted_personal_number,
  org_number_holds_personal_number,
  org_number_is_personal_identifier,
  personal_number_digits,
)
from api.customers.protect_personal_number import (
  encrypt_customer_personal_number,
  mask_customer_row,
  mask_stored_customer_personal_number,
  reveal_stored_customer_personal_number,
)
from api.events.bus import event_bus
from api.events.types import CustomerCreated, event
from api.invoices import service as invoices
from api.parties.exports import export_response, register_export
from api.parties.rows import attempt, insert_returning, json_rows, select_rows, sqlstate, update_returning
from api.reports import service as xlsx
from api.sie import service as register
from api.vat import service as vat

router = APIRouter(tags=["customers"])


def _now_iso() -> str:
  """new Date().toISOString()."""
  return iso_string(datetime.now(UTC))


def _org_details(body: dict[str, Any]) -> dict[str, Any]:
  return {"orgNumber": body["org_number"]} if "org_number" in body else {}


@router.get("/customers", summary="List the customer roster", response_model=None)
@with_route_context("customer.list")
async def list_customers(ctx: RouteContext) -> Response:
  """Archived rows (soft-deleted via the v1 API) stay in the table for BFL retention but are not part of the roster:
  the same `archived_at IS NULL` filter as the v1 list. Sorted by name as localeCompare(..., 'sv') did (Postgres' ICU
  sv-SE collation), ties in id order; each row's personnummer masked."""
  result = await attempt(
    ctx.session,
    """
      SELECT * FROM customers WHERE company_id = :c AND archived_at IS NULL
      ORDER BY coalesce(name, '') COLLATE "sv-SE-x-icu", id
    """,
    {"c": ctx.company_id},
  )
  if result.error is not None:
    ctx.log.error("customer list failed", error=str(result.error))
    return error_response(result.error, ctx.log, request_id=ctx.request_id)
  return JSONResponse({"data": [mask_customer_row(row) for row in json_rows(result)]})


async def _validate_vat_or_log(ctx: RouteContext, vat_number: str, log: Any, message: str, **fields: Any) -> dict[str, Any] | None:
  """validateVatNumber inside the TS's try/catch (non-blocking): None when it failed. An unported owner is not a VIES
  failure (PLAN 4.10), so PortStub propagates."""
  try:
    return await vat.validate_vat_number(vat_number)
  except PortStub:
    raise
  except Exception as err:
    log.warning(message, error=str(err), **fields)
    return None


@router.post("/customers", summary="Create a customer", response_model=None)
@with_route_context("customer.create", require_write=True)
async def create_customer(request: Request, ctx: RouteContext) -> Response:
  log = ctx.log
  try:
    body = zod_output(await validate_body(request, CreateCustomerSchema, log=log, operation="customer.create"))
  except ValidationFailed as failed:
    return failed.response

  # Unset payment terms follow the company's own default, not a hardcoded 30.
  default_payment_terms = await resolve_default_payment_terms(ctx.session, ctx.company_id, body.get("default_payment_terms"))

  values: dict[str, Any] = {
    "user_id": ctx.user.id,
    "company_id": ctx.company_id,
    "name": body["name"],
    "customer_type": body["customer_type"],
    "customer_number": body.get("customer_number") or None,
    "contact_person": body.get("contact_person"),
  }
  for key in ("email", "phone"):
    if key in body:
      values[key] = body[key]
  values["invoice_email_cc_addresses"] = body.get("invoice_email_cc_addresses")
  values["invoice_email_bcc_addresses"] = body.get("invoice_email_bcc_addresses")
  for key in ("address_line1", "address_line2", "postal_code", "city"):
    if key in body:
      values[key] = body[key]
  values["country"] = body["country"] if body.get("country") is not None else "SE"
  for key in ("org_number", "vat_number"):
    if key in body:
      values[key] = body[key]
  values["personal_number"] = encrypt_customer_personal_number(body.get("personal_number"))
  values["language"] = body.get("language") or "sv"
  values["default_payment_terms"] = default_payment_terms
  if "notes" in body:
    values["notes"] = body["notes"]

  inserted = await insert_returning(ctx.session, "customers", values)
  if inserted.error is not None:
    if sqlstate(inserted.error) == "23505":
      return error_response_from_code("CUSTOMER_DUPLICATE_ORG_NUMBER", log, request_id=ctx.request_id, details=_org_details(body))
    log.error("customer insert failed", error=str(inserted.error))
    return error_response_from_code("CUSTOMER_CREATE_FAILED", log, request_id=ctx.request_id, details={"reason": get_error_message(inserted.error)})
  data = json_rows(inserted)[0]

  # Auto-validate the VAT number of an EU business customer (non-blocking).
  if body["customer_type"] == "eu_business" and body.get("vat_number"):
    vat_result = await _validate_vat_or_log(ctx, body["vat_number"], log, "auto-VIES validation failed on customer create", customerId=data["id"])
    if vat_result is not None and vat_result.get("valid"):
      # The update's own error was not read.
      await attempt(
        ctx.session,
        "UPDATE customers SET vat_number_validated = true, vat_number_validated_at = CAST(CAST(:at AS text) AS timestamptz) WHERE id = CAST(:id AS uuid) AND company_id = :c",  # noqa: E501
        {"at": _now_iso(), "id": data["id"], "c": ctx.company_id},
      )
      data["vat_number_validated"] = True
      data["vat_number_validated_at"] = _now_iso()

  safe_customer = mask_customer_row(data)
  await event_bus.emit(event(CustomerCreated(customer=safe_customer, company_id=str(ctx.company_id), user_id=str(ctx.user.id))), session=ctx.session)
  return JSONResponse({"data": safe_customer})


# The status line columns: the customer card says what the invoice list says.
CARD_INVOICE_COLUMNS = (
  "id",
  "invoice_number",
  "external_invoice_number",
  "invoice_date",
  "due_date",
  "status",
  "total",
  "currency",
  "ore_rounding",
  "remaining_amount",
  "paid_at",
  "document_type",
  "credited_invoice_id",
  "credit_undone_at",
  "is_self_billed",
  "quote_status",
  "valid_until",
)


@router.get("/customers/{customer_id}", summary="Get one customer with its invoices", response_model=None)
@with_route_context("customer.get")
async def get_customer(ctx: RouteContext, customer_id: str) -> Response:
  op_log = ctx.log.bind(customerId=customer_id)
  found = await select_rows(ctx.session, "customers", {"id": customer_id, "company_id": ctx.company_id})
  if found.error is not None:
    op_log.error("customer fetch failed", error=str(found.error))
    return error_response_from_code("INTERNAL_ERROR", op_log, request_id=ctx.request_id, details={"reason": get_error_message(found.error)})
  if len(found.rows) != 1:
    return error_response_from_code("CUSTOMER_NOT_FOUND", op_log, request_id=ctx.request_id)

  linked = await select_rows(
    ctx.session,
    "invoices",
    {"customer_id": customer_id, "company_id": ctx.company_id},
    columns=", ".join(CARD_INVOICE_COLUMNS),
    order="invoice_date DESC, id ASC",
  )
  # The error was not read: `invoices || []`.
  linked_rows = json_rows(linked) if linked.error is None else []
  return JSONResponse({"data": {**mask_customer_row(json_rows(found)[0]), "invoices": linked_rows}})


@router.patch("/customers/{customer_id}", summary="Update a customer", response_model=None)
@with_route_context("customer.update", require_write=True)
async def update_customer(request: Request, ctx: RouteContext, customer_id: str) -> Response:
  op_log = ctx.log.bind(customerId=customer_id)
  request_id = ctx.request_id
  try:
    body = zod_output(await validate_body(request, UpdateCustomerSchema, log=op_log, operation="customer.update"))
  except ValidationFailed as failed:
    return failed.response

  found = await select_rows(
    ctx.session, "customers", {"id": customer_id, "company_id": ctx.company_id}, columns="id, customer_type, country, vat_number, org_number"
  )
  if found.error is not None or len(found.rows) != 1:
    if found.error is None:
      return error_response_from_code("CUSTOMER_NOT_FOUND", op_log, request_id=request_id)
    op_log.error("customer lookup before update failed", error=str(found.error))
    return error_response_from_code("CUSTOMER_UPDATE_FAILED", op_log, request_id=request_id)
  existing = found.rows[0]

  # No ordinary read returns the stored personnummer, only '********-1234' (or '********-????' when it could not be
  # decrypted). A client that PATCHes back a customer it just read submits one of those: it counts as "field not
  # supplied", so it is not validated, stored or treated as a clear.
  personal_number_submitted = "personal_number" in body and not is_masked_personal_number(body["personal_number"])
  submitted_value = body.get("personal_number")

  effective_type = body["customer_type"] if body.get("customer_type") is not None else existing["customer_type"]
  if personal_number_submitted and submitted_value and effective_type != "individual":
    return error_response_from_code("CUSTOMER_PERSONAL_NUMBER_NOT_ALLOWED", op_log, request_id=request_id)

  # A Swedish enskild firma's org number IS its owner's personnummer, so swedish_business accepts one and the lists
  # mask it; only the foreign business types refuse it. Judged on the org number the row will END UP with ('' is a
  # clear and stays one: only an absent org_number falls back to the stored value).
  effective_org_number = body["org_number"] if body.get("org_number") is not None else existing["org_number"]
  if is_personal_number_org_number_disallowed(effective_type, effective_org_number):
    return error_response_from_code("CUSTOMER_ORG_NUMBER_IS_PERSONAL", op_log, request_id=request_id)

  # The mirror image for individuals: a personnummer submitted as org_number is moved into personal_number (encrypted)
  # and org_number is cleared, as CreateCustomerSchema does. Next to a DIFFERENT plaintext personal_number they
  # conflict.
  rerouted = normalize_rerouted_personal_number(body["org_number"]) if org_number_holds_personal_number(effective_type, body.get("org_number")) else None
  if rerouted and personal_number_submitted and submitted_value and personal_number_digits(submitted_value) != personal_number_digits(rerouted):
    return error_response_from_code("CUSTOMER_PERSONAL_NUMBER_CONFLICT", op_log, request_id=request_id)

  # Country vs type vs VAT prefix on the row as it will END UP (#2025), judged only when one of the three is in the
  # body: a legacy row that is already contradictory must still be able to change its email.
  country_rule_touched = "customer_type" in body or "country" in body or "vat_number" in body
  country_issue = (
    vat.check_country_consistency(
      party_type=effective_type,
      country=body["country"] if body.get("country") is not None else existing["country"],
      vat_number=body["vat_number"] if body.get("vat_number") is not None else existing["vat_number"],
    )
    if country_rule_touched
    else None
  )
  if country_issue:
    messages = vat.COUNTRY_CONSISTENCY_MESSAGES[country_issue]
    return error_response_from_code(
      "CUSTOMER_COUNTRY_MISMATCH",
      op_log,
      request_id=request_id,
      message_sv=messages["sv"],
      message_en=messages["en"],
      details={"issue": country_issue, "field": "country"},
    )

  update_data: dict[str, Any] = {}
  for key in ("name", "customer_type"):
    if key in body:
      update_data[key] = body[key]
  # Empty string clears the customer number, same as an explicit null.
  if "customer_number" in body:
    update_data["customer_number"] = body["customer_number"] or None
  for key in (
    "contact_person",
    "email",
    "phone",
    "invoice_email_cc_addresses",
    "invoice_email_bcc_addresses",
    "address_line1",
    "address_line2",
    "postal_code",
    "city",
    "country",
  ):
    if key in body:
      update_data[key] = body[key]
  if "org_number" in body:
    update_data["org_number"] = None if rerouted else body["org_number"]
  if "vat_number" in body:
    update_data["vat_number"] = body["vat_number"]
  if rerouted and not (personal_number_submitted and submitted_value):
    update_data["personal_number"] = encrypt_customer_personal_number(rerouted)
  elif personal_number_submitted:
    # Stored as ciphertext; customers_personal_number_check accepts that shape only.
    update_data["personal_number"] = encrypt_customer_personal_number(submitted_value)
  elif "customer_type" in body and effective_type != "individual":
    update_data["personal_number"] = None
  for key in ("language", "default_payment_terms", "notes"):
    if key in body:
      update_data[key] = body[key]

  updated = await update_returning(ctx.session, "customers", update_data, {"id": customer_id, "company_id": ctx.company_id})
  if updated.error is not None:
    if sqlstate(updated.error) == "23505":
      return error_response_from_code("CUSTOMER_DUPLICATE_ORG_NUMBER", op_log, request_id=request_id, details=_org_details(body))
    op_log.error("customer update failed", error=str(updated.error))
    return error_response_from_code("CUSTOMER_UPDATE_FAILED", op_log, request_id=request_id, details={"reason": get_error_message(updated.error)})
  if len(updated.rows) != 1:
    return error_response_from_code("CUSTOMER_NOT_FOUND", op_log, request_id=request_id)
  data = json_rows(updated)[0]

  # Re-run VIES when the VAT number changes on an EU business customer (non-blocking).
  is_eu_business = (body.get("customer_type") or data["customer_type"]) == "eu_business"
  if "vat_number" in body and is_eu_business:
    try:
      if body["vat_number"]:
        vat_result = await vat.validate_vat_number(body["vat_number"])
        columns = vat.vat_validation_columns(vat_result, existing["vat_number"], body["vat_number"])
        if columns:
          await attempt(
            ctx.session,
            """
              UPDATE customers SET vat_number_validated = :v, vat_number_validated_at = CAST(CAST(:at AS text) AS timestamptz)
              WHERE id = CAST(:id AS uuid) AND company_id = :c
            """,
            {"v": columns["vat_number_validated"], "at": columns["vat_number_validated_at"], "id": customer_id, "c": ctx.company_id},
          )
          data["vat_number_validated"] = columns["vat_number_validated"]
          data["vat_number_validated_at"] = columns["vat_number_validated_at"]
      else:
        await attempt(
          ctx.session,
          "UPDATE customers SET vat_number_validated = false, vat_number_validated_at = NULL WHERE id = CAST(:id AS uuid) AND company_id = :c",
          {"id": customer_id, "c": ctx.company_id},
        )
        data["vat_number_validated"] = False
        data["vat_number_validated_at"] = None
    except PortStub:
      raise
    except Exception as err:
      op_log.warning("auto-VIES validation failed on customer update", error=str(err))

  # Type, country, VAT number or its validation may have changed: open drafts to this customer re-derive their VAT
  # header from it.
  await invoices.sync_draft_vat_headers_for_customer(ctx.session, ctx.company_id, customer_id)

  return JSONResponse({"data": mask_customer_row(data)})


@router.delete("/customers/{customer_id}", summary="Delete a customer nothing needs", response_model=None)
@with_route_context("customer.delete", require_write=True)
async def delete_customer(ctx: RouteContext, customer_id: str) -> Response:
  """invoices, sales_orders, projects and deadlines reference customers ON DELETE SET NULL, so the delete itself never
  refuses: it would leave invoices without their buyer (crm#263). Refused while anything that needs the customer
  still points at it."""
  op_log = ctx.log.bind(customerId=customer_id)
  check = await check_customer_deletable(ctx.session, ctx.company_id, customer_id)
  if not check.deletable:
    assert check.code is not None
    return error_response_from_code(check.code, op_log, request_id=ctx.request_id, details={"dependents": check.dependents.to_dict()})

  deleted = await attempt(
    ctx.session,
    "DELETE FROM customers WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c RETURNING id",
    {"id": customer_id, "c": ctx.company_id},
  )
  if deleted.error is not None:
    if sqlstate(deleted.error) == "23503":
      return error_response_from_code("CUSTOMER_HAS_INVOICES", op_log, request_id=ctx.request_id)
    op_log.error("customer delete failed", error=str(deleted.error))
    return error_response_from_code("CUSTOMER_DELETE_FAILED", op_log, request_id=ctx.request_id, details={"reason": get_error_message(deleted.error)})
  if not deleted.rows:
    return error_response_from_code("CUSTOMER_NOT_FOUND", op_log, request_id=ctx.request_id)
  return JSONResponse({"success": True})


@router.get("/customers/{customer_id}/personal-number", summary="Reveal a customer's personnummer", response_model=None)
@with_route_context("customer.personal_number.reveal", require_write=True)
async def reveal_personal_number(ctx: RouteContext, customer_id: str) -> Response:
  """The deliberate drill-in behind the mask: the full personnummer of one individual customer. Gated on the write
  role though it only reads (a viewer keeps seeing the mask). The read is logged with the actor, never the value;
  audit_log is written by DB triggers only, so this is a structured application log."""
  op_log = ctx.log.bind(customerId=customer_id)
  found = await select_rows(ctx.session, "customers", {"id": customer_id, "company_id": ctx.company_id}, columns="id, personal_number")
  if found.error is not None:
    op_log.error("customer fetch before personal number reveal failed", error=str(found.error))
    return error_response_from_code("INTERNAL_ERROR", op_log, request_id=ctx.request_id, details={"reason": get_error_message(found.error)})
  if len(found.rows) != 1:
    return error_response_from_code("CUSTOMER_NOT_FOUND", op_log, request_id=ctx.request_id)
  stored = found.rows[0]["personal_number"]
  if not stored:
    return error_response_from_code("CUSTOMER_NO_PERSONAL_NUMBER", op_log, request_id=ctx.request_id)

  try:
    personal_number = reveal_stored_customer_personal_number(stored)
  except PortStub:
    raise
  except Exception as err:
    # The row state the mask renders as '********-????': the specific code, so the UI can ask the user to retype it.
    op_log.error("customer personal_number decrypt failed on reveal", reason=str(err))
    return error_response_from_code("CUSTOMER_PERSONAL_NUMBER_UNREADABLE", op_log, request_id=ctx.request_id)

  # Attributable without being a leak: who revealed which customer, never the number itself.
  op_log.info("customer personal number revealed", userId=str(ctx.user.id))
  return JSONResponse({"data": {"personal_number": personal_number}})


def customer_export_row(c: dict[str, Any]) -> list[Any]:
  """One customer as the export's cells. personal_number holds AES-256-GCM ciphertext: decrypt-and-mask exactly like
  the read surfaces ('********-1234', never the ciphertext, never the full number; a decrypt failure is the
  placeholder mask). org_number gets the same treatment when it IS a personnummer (an enskild firma, or a legacy
  individual row); the column is the identifier either way, so it is masked, not dropped."""
  if org_number_is_personal_identifier(c.get("customer_type"), c.get("org_number")):
    identifier = mask_customer_personal_number(c.get("org_number"))
  else:
    identifier = c["org_number"] if c.get("org_number") is not None else mask_stored_customer_personal_number(c.get("personal_number"))
  return [
    c.get("name"),
    identifier,
    c.get("customer_type"),
    c.get("email"),
    c.get("phone"),
    c.get("address_line1"),
    c.get("address_line2"),
    c.get("postal_code"),
    c.get("city"),
    c.get("country"),
    c.get("vat_number"),
    c.get("default_payment_terms"),
    c.get("notes"),
    c.get("customer_number"),
  ]


def customer_export_columns() -> list[dict[str, Any]]:
  # Headers match the customer importer's detector keywords so files round-trip. Kundnummer is appended, not inserted
  # next to the name: the established column order is what downstream sheets read by position.
  headers = ["Namn", "Org-/personnummer", "Kundtyp", "E-post", "Telefon", "Adress", "Adressrad 2", "Postnummer", "Ort", "Land", "VAT-nummer"]
  return [
    *(xlsx.text_column(h) for h in headers),
    xlsx.integer_column("Betalningsvillkor"),
    xlsx.text_column("Anteckning"),
    xlsx.text_column("Kundnummer"),
  ]


@router.get("/export/customers", summary="Download the customer register", response_model=None)
@with_route_context("customer.export")
async def export_customers(request: Request, ctx: RouteContext) -> Response:
  """xlsx (default) or csv (?format=csv). Read-only: viewers may export."""
  log = ctx.log
  fmt = register.parse_export_format(request.query_params.get("format"))
  try:
    customers = await select_rows(ctx.session, "customers", {"company_id": ctx.company_id}, order="name ASC")
    if customers.error is not None:
      raise customers.error
    rows = json_rows(customers)
    built = await register_export(
      ctx,
      sheet={"name": "Kunder", "columns": customer_export_columns(), "rows": rows, "map_row": customer_export_row},
      fmt=fmt,
      slug="kunder",
    )
    log.info("register exported", entity="customers", format=fmt, rowCount=len(rows))
    return export_response(built)
  except Exception as err:
    log.error("customer export failed", error=str(err))  # noqa: TRY400 (the TS's log.error, no traceback)
    return error_response(err, log, request_id=ctx.request_id)
