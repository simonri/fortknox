"""Customer register (kundregister) create and update: the one write path behind POST /customers and PATCH
/customers/{id}, the v1 POST, PATCH and bulk-create, and the approval of an agent's staged gnubok_create_customer /
gnubok_update_customer (ports of src/lib/customers/customer-commands.ts and customer-failure-response.ts).

CreateCustomerSchema and UpdateCustomerSchema (api.common.api_schemas.parties) are the one rule set; the input here is
their parsed output (`zod_output`), so a field nobody sent is absent.
"""

from datetime import datetime
from typing import Any, Final

from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.errors import error_response_from_code
from api.common.js_regex import js_re
from api.common.port_stub import PortStub
from api.customers.default_payment_terms import resolve_default_payment_terms
from api.customers.mask_personal_number import is_masked_personal_number, mask_customer_personal_number
from api.customers.personal_number_shape import (
  is_org_number_refused_on_individual,
  is_personal_number_org_number_disallowed,
  normalize_rerouted_personal_number,
  org_number_holds_personal_number,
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
from api.parties.rows import insert_returning, json_rows, select_rows, sqlstate, update_returning
from api.vat import service as vat

# The stored ciphertext shape of customers.personal_number (customers_personal_number_check). A staged operation carries
# the personnummer only in this form: the staging PII guard keeps the plaintext out of pending_operations.
PERSONAL_NUMBER_CIPHERTEXT_RE = js_re(r"^[0-9a-f]{76,255}$")

CUSTOMER_WRITE_FAILURES = ("CUSTOMER_CREATE_FAILED", "CUSTOMER_UPDATE_FAILED")


class _NotSupplied:
  pass


NOT_SUPPLIED: Final = _NotSupplied()
"""`personalNumberCiphertext: undefined`: the change leaves the personnummer out (None clears it)."""

# Fields an update copies onto the row as sent.
UPDATE_FIELDS = (
  "name",
  "customer_type",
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
  "org_number",
  "vat_number",
  "language",
  "default_payment_terms",
  "invoice_send_way",
  "notes",
  "archived_at",
)

# Fields whose empty string is a clear, stored as null.
BLANK_IS_NONE = ("customer_number", "invoice_reference", "invoice_marking", "address_state")

_UNVERIFIED: dict[str, Any] = {"vat_number_validated": False, "vat_number_validated_at": None}


def _refuse(code: str, field: str) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, details={"field": field})


def _duplicate_org_number() -> OperationOutcome:
  """Never echoes the value: for a sole trader it is the personnummer."""
  return _refuse("CUSTOMER_DUPLICATE_ORG_NUMBER", "org_number")


def _empty_change() -> OperationOutcome:
  return OperationOutcome(
    ok=False,
    code="VALIDATION_ERROR",
    message_sv="Ange minst ett fält att ändra.",
    details={"field": "body", "message": "At least one field must be supplied for update."},
  )


def _country_mismatch(issue: vat.CountryConsistencyIssue) -> OperationOutcome:
  messages = vat.COUNTRY_CONSISTENCY_MESSAGES[issue]
  return OperationOutcome(
    ok=False,
    code="CUSTOMER_COUNTRY_MISMATCH",
    message_sv=messages["sv"],
    details={"field": "country", "issue": issue, "message_sv": messages["sv"], "message_en": messages["en"]},
  )


def _read_ciphertext(ciphertext: str) -> str | None:
  """The plaintext behind a ciphertext, or None when it cannot be read."""
  try:
    return reveal_stored_customer_personal_number(ciphertext)
  except PortStub:
    raise
  except Exception:
    return None


async def _vies_columns(ctx: OperationContext, vat_number: str, previous_vat_number: str | None) -> dict[str, Any] | None:
  """The VIES columns for an EU business's VAT number, resolved before the write so the stored row never shows a stale
  verdict. Best effort: a VIES error leaves the number unverified, never fails the save. An unported owner is not a
  VIES error (PLAN 4.10), so PortStub propagates."""
  try:
    columns = vat.vat_validation_columns(await vat.validate_vat_number(vat_number), previous_vat_number, vat_number)
  except PortStub:
    raise
  except Exception as err:
    ctx.log.warning("auto-VIES validation failed on customer save", error=str(err))
    return dict(_UNVERIFIED)
  if columns is None:
    return None
  at = columns["vat_number_validated_at"]
  return {"vat_number_validated": columns["vat_number_validated"], "vat_number_validated_at": datetime.fromisoformat(at) if isinstance(at, str) else at}


async def create_customer(
  ctx: OperationContext, body: dict[str, Any], *, dry_run: bool = False, personal_number_ciphertext: str | None = None
) -> OperationOutcome:
  """Create one customer. The dry run answers the would-be record (no id, no timestamps, VAT unverified: VIES runs only
  on the real insert). `personal_number_ciphertext` is for a caller that holds no plaintext (the approval of a staged
  create) and wins over the body's personal_number."""
  ciphertext = personal_number_ciphertext or None
  plaintext = None if ciphertext else body.get("personal_number") or None
  # The schema refuses a plaintext personnummer on a business; a staged ciphertext gets the same rule here.
  if (ciphertext or plaintext) and body["customer_type"] != "individual":
    return _refuse("CUSTOMER_PERSONAL_NUMBER_NOT_ALLOWED", "personal_number")

  row: dict[str, Any] = {
    "name": body["name"],
    "customer_type": body["customer_type"],
    # Empty string clears the customer number, same as an explicit null.
    "customer_number": body.get("customer_number") or None,
    "contact_person": body.get("contact_person"),
    "email": body.get("email") or None,
    "phone": body.get("phone"),
    "invoice_email_cc_addresses": body.get("invoice_email_cc_addresses"),
    "invoice_email_bcc_addresses": body.get("invoice_email_bcc_addresses"),
    "address_line1": body.get("address_line1"),
    "address_line2": body.get("address_line2"),
    "postal_code": body.get("postal_code"),
    "city": body.get("city"),
    # Blank is none, as on the update below.
    "address_state": body.get("address_state") or None,
    # Always a code here: the schema resolves an omitted country.
    "country": body["country"],
    "org_number": body.get("org_number") or None,
    "vat_number": body.get("vat_number") or None,
    "language": body["language"] if body.get("language") is not None else "sv",
    # Unset payment terms follow the company's own default, not a hardcoded 30.
    "default_payment_terms": await resolve_default_payment_terms(ctx.session, ctx.company_id, body.get("default_payment_terms")),
    "invoice_reference": body.get("invoice_reference") or None,
    "invoice_marking": body.get("invoice_marking") or None,
    # Null follows the company's send order.
    "invoice_send_way": body.get("invoice_send_way"),
    "notes": body.get("notes"),
  }

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "id": None,
        **row,
        "vat_number_validated": False,
        "personal_number": mask_customer_personal_number(plaintext) if plaintext else mask_stored_customer_personal_number(ciphertext),
        "archived_at": None,
        "created_at": None,
        "updated_at": None,
      },
    )

  vies = await _vies_columns(ctx, row["vat_number"], None) if row["customer_type"] == "eu_business" and row["vat_number"] else None

  inserted = await insert_returning(
    ctx.session,
    "customers",
    {
      **row,
      "user_id": ctx.user_id,
      "company_id": ctx.company_id,
      **(vies or _UNVERIFIED),
      # Stored as ciphertext; customers_personal_number_check accepts that shape only.
      "personal_number": ciphertext or encrypt_customer_personal_number(plaintext),
    },
  )
  if inserted.error is not None:
    if sqlstate(inserted.error) == "23505":
      return _duplicate_org_number()
    ctx.log.error("customer insert failed", error=str(inserted.error))
    return OperationOutcome(ok=False, code="CUSTOMER_CREATE_FAILED", error=inserted.error)

  # The inserted row carries the ciphertext; nothing past this point sees it.
  customer = mask_customer_row(json_rows(inserted)[0])
  await event_bus.emit(event(CustomerCreated(customer=customer, company_id=str(ctx.company_id), user_id=str(ctx.user_id))), session=ctx.session)
  return OperationOutcome(ok=True, data=customer, created=True)


async def update_customer(
  ctx: OperationContext,
  customer_id: str,
  body: dict[str, Any],
  *,
  dry_run: bool = False,
  personal_number_ciphertext: str | None | _NotSupplied = NOT_SUPPLIED,
) -> OperationOutcome:
  """Update one customer with the fields sent. Every rule is judged on the row as it will END UP, but only when the
  fields it reads are part of the change: a legacy row that already breaks one must still be able to change its email.
  The dry run answers the would-be record and `changes` (each changed field, from and to), after the same checks.

  `body` may carry archived_at None, which un-archives (the v1 PATCH contract)."""
  staged = not isinstance(personal_number_ciphertext, _NotSupplied)
  ciphertext = None if isinstance(personal_number_ciphertext, _NotSupplied) else personal_number_ciphertext

  # A masked personnummer is "not supplied" (see below), so it alone is no change.
  if not staged and not any(not (key == "personal_number" and is_masked_personal_number(value)) for key, value in body.items()):
    return _empty_change()

  key = {"id": customer_id, "company_id": ctx.company_id}
  found = await select_rows(ctx.session, "customers", key)
  if found.error is not None:
    ctx.log.error("customer lookup before update failed", error=str(found.error))
    return OperationOutcome(ok=False, code="CUSTOMER_UPDATE_FAILED", error=found.error)
  if not found.rows:
    return OperationOutcome(ok=False, code="CUSTOMER_NOT_FOUND")
  existing = json_rows(found)[0]

  # What the change does to the personnummer. No read returns the stored value, only '********-1234' (or
  # '********-????' when it could not be decrypted), so a client echoing back what it read submits a mask: that is "not
  # supplied", never validated, stored or treated as a clear.
  plaintext_submitted = not staged and "personal_number" in body and not is_masked_personal_number(body["personal_number"])
  submitted_plaintext = _read_ciphertext(ciphertext) if ciphertext else body["personal_number"] if plaintext_submitted else None
  personal_number_value = bool(ciphertext) or bool(plaintext_submitted and body["personal_number"])

  def ends_up(field: str) -> Any:
    """`input[field] ?? existing[field]`: '' is a clear and stays a clear."""
    return body[field] if body.get(field) is not None else existing[field]

  effective_type = ends_up("customer_type")
  if personal_number_value and effective_type != "individual":
    return _refuse("CUSTOMER_PERSONAL_NUMBER_NOT_ALLOWED", "personal_number")

  # A Swedish enskild firma's org number IS its owner's personnummer, so swedish_business accepts one and the lists
  # mask it; only the foreign business types, which cannot have one, refuse it.
  effective_org_number = ends_up("org_number")
  if is_personal_number_org_number_disallowed(effective_type, effective_org_number):
    return _refuse("CUSTOMER_ORG_NUMBER_IS_PERSONAL", "org_number")

  # An individual has no org number.
  individual_org_number = effective_org_number if "org_number" in body or "customer_type" in body else None
  if is_org_number_refused_on_individual(effective_type, individual_org_number):
    return _refuse("CUSTOMER_ORG_NUMBER_ON_INDIVIDUAL", "org_number")

  # The mirror image: a personnummer as an individual's org_number is the personnummer in the wrong field. It is stored
  # encrypted in personal_number and org_number is cleared; a type change to individual moves a stored one the same way.
  # Next to a DIFFERENT personnummer in the same change the two conflict.
  rerouted = normalize_rerouted_personal_number(individual_org_number) if org_number_holds_personal_number(effective_type, individual_org_number) else None
  if rerouted and personal_number_value and submitted_plaintext and personal_number_digits(submitted_plaintext) != personal_number_digits(rerouted):
    return _refuse("CUSTOMER_PERSONAL_NUMBER_CONFLICT", "org_number")

  # Country vs type vs VAT prefix (#2025).
  if "customer_type" in body or "country" in body or "vat_number" in body:
    issue = vat.check_country_consistency(party_type=effective_type, country=ends_up("country"), vat_number=ends_up("vat_number"))
    if issue:
      return _country_mismatch(issue)

  update_data: dict[str, Any] = {field: body[field] for field in UPDATE_FIELDS if field in body}
  for field in BLANK_IS_NONE:
    if field in body:
      update_data[field] = body[field] or None
  if rerouted:
    update_data["org_number"] = None
  if rerouted and not personal_number_value:
    update_data["personal_number"] = encrypt_customer_personal_number(rerouted)
  elif staged:
    update_data["personal_number"] = ciphertext
  elif plaintext_submitted:
    update_data["personal_number"] = encrypt_customer_personal_number(body["personal_number"])
  elif "customer_type" in body and effective_type != "individual":
    update_data["personal_number"] = None

  if not update_data:
    return _empty_change()

  if dry_run:
    current = mask_customer_row(existing)
    proposed = mask_customer_row({**existing, **update_data})
    changes = {field: {"from": current.get(field), "to": proposed.get(field)} for field in update_data if current.get(field) != proposed.get(field)}
    return OperationOutcome(ok=True, dry_run=True, preview={**proposed, "changes": changes})

  # VIES on an EU business's changed VAT number, resolved before the write.
  if "vat_number" in body and effective_type == "eu_business":
    update_data |= (await _vies_columns(ctx, body["vat_number"], existing["vat_number"]) or {}) if body["vat_number"] else _UNVERIFIED

  updated = await update_returning(ctx.session, "customers", update_data, key)
  if updated.error is not None:
    if sqlstate(updated.error) == "23505":
      return _duplicate_org_number()
    ctx.log.error("customer update failed", error=str(updated.error))
    return OperationOutcome(ok=False, code="CUSTOMER_UPDATE_FAILED", error=updated.error)
  if not updated.rows:
    return OperationOutcome(ok=False, code="CUSTOMER_NOT_FOUND")

  # Type, country, VAT number or its validation may have changed: open drafts to this customer re-derive their VAT
  # header from it.
  await invoices.sync_draft_vat_headers_for_customer(ctx.session, ctx.company_id, customer_id)

  return OperationOutcome(ok=True, data=mask_customer_row(json_rows(updated)[0]))


def customer_failure_response(outcome: OperationOutcome, log: Any, request_id: str) -> Response:
  """A refusal as the dashboard response: a write failure carries the database reason, the country rule its own Swedish
  and English text, and every other code is its structured error. This door has always answered the registry message,
  not the command's message_sv (the empty-update refusal's own sentence reaches v1 and MCP only)."""
  if outcome.code == "CUSTOMER_COUNTRY_MISMATCH":
    details = dict(outcome.details or {})
    message_sv, message_en = details.pop("message_sv", None), details.pop("message_en", None)
    return error_response_from_code(outcome.code, log, request_id=request_id, message_sv=message_sv, message_en=message_en, details=details)
  refusal = OperationOutcome(ok=False, code=outcome.code, details=outcome.details, error=outcome.error)
  return operations.session_failure_response(refusal, log, request_id, write_failure_codes=CUSTOMER_WRITE_FAILURES)
