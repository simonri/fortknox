"""Supplier register (leverantörsregister) create and update: the one write path behind POST /suppliers and PUT
/suppliers/{id}, the v1 POST and PATCH, and the approval of an agent's staged gnubok_create_supplier /
gnubok_update_supplier (ports of src/lib/suppliers/create-supplier.ts and update-supplier.ts).

CreateSupplierSchema and UpdateSupplierSchema (api.common.api_schemas.parties) are the one rule set; the input here is
their parsed output (`zod_output`), so a field nobody sent is absent.
"""

from typing import Any

from api.accounts.ops import attempt, failure
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.invariants.uuid import UUID_PATTERN
from api.common.zod import js_trim
from api.dimensions.resolver import dimensions_bag_key, normalize_line_dimensions
from api.events.bus import event_bus
from api.events.types import SupplierCreated, event
from api.parties.rows import insert_returning, json_rows, select_rows, sqlstate, update_returning
from api.supplier_invoices.due_date import supplier_payment_terms_days
from api.suppliers.default_dimensions import refuse_unknown_supplier_dimensions

# The supplier record every door reads back.
SUPPLIER_COLUMNS = (
  "id",
  "name",
  "supplier_type",
  "email",
  "phone",
  "address_line1",
  "address_line2",
  "postal_code",
  "city",
  "country",
  "org_number",
  "vat_number",
  "bankgiro",
  "plusgiro",
  "bank_account",
  "clearing_number",
  "account_number",
  "iban",
  "bic",
  "default_expense_account",
  "default_payment_terms",
  "default_currency",
  "self_billing_agreement_ref",
  "auto_debit",
  "default_dimensions",
  "notes",
  "party_id",
  "archived_at",
  "created_at",
  "updated_at",
)

WRITABLE_FIELDS = tuple(c for c in SUPPLIER_COLUMNS if c not in ("id", "party_id", "created_at", "updated_at"))

# The invoices of the supplier still to be paid: a changed auto_debit applies to them as well as to new ones (the insert
# trigger inherit_supplier_auto_debit), so the open invoice of a supplier that turns out to debit itself leaves the
# to-pay lists at once (crm#1463).
UNSETTLED_INVOICE_STATUSES = ("registered", "approved", "partially_paid", "overdue")

# Where the supplier is paid. A change here reroutes future payment files, the classic supplier-fraud move, so the
# preview flags it for the approver.
PAYMENT_FIELDS = frozenset({"bankgiro", "plusgiro", "bank_account", "clearing_number", "account_number", "iban", "bic"})

# The fields historical verifikationer reference through their join to the supplier: räkenskapsinformation under BFL 7
# kap 1 §, frozen once the supplier is archived. Notes, payment terms, defaults and contact details are not.
IDENTIFYING_FIELDS = PAYMENT_FIELDS | {
  "name",
  "supplier_type",
  "org_number",
  "vat_number",
  "address_line1",
  "address_line2",
  "postal_code",
  "city",
  "country",
}

_ARCHIVED_MESSAGE = "Supplier is archived; identifying fields (name, address, banking, org/vat number) are räkenskapsinformation under BFL 7 kap 1 § and cannot be edited. Un-archive (archived_at: null) first if a correction is needed."  # noqa: E501
_ARCHIVED_MESSAGE_SV = "Leverantören är arkiverad. Namn, adress, bankuppgifter och org- eller momsnummer är räkenskapsinformation (BFL 7 kap. 1 §) och kan inte ändras. Återställ leverantören först om uppgifterna behöver rättas."  # noqa: E501


def _record(row: dict[str, Any]) -> dict[str, Any]:
  return {column: row[column] for column in SUPPLIER_COLUMNS}


def _set_or_none(value: str | None) -> str | None:
  """An empty field means "not set" on create: stored as null, never as ''."""
  return js_trim(value) or None if value is not None else None


def _supplier_row(body: dict[str, Any]) -> dict[str, Any]:
  """The row a validated input inserts, with the register's defaults. A default dimension bag is named only when it has
  codes."""
  default_dimensions = normalize_line_dimensions({"dimensions": body.get("default_dimensions")})
  return {
    "name": body["name"],
    "supplier_type": body["supplier_type"] if body.get("supplier_type") is not None else "swedish_business",
    "email": _set_or_none(body.get("email")),
    "phone": _set_or_none(body.get("phone")),
    "address_line1": _set_or_none(body.get("address_line1")),
    "address_line2": _set_or_none(body.get("address_line2")),
    "postal_code": _set_or_none(body.get("postal_code")),
    "city": _set_or_none(body.get("city")),
    "country": body["country"] if body.get("country") is not None else "SE",
    "org_number": _set_or_none(body.get("org_number")),
    "vat_number": _set_or_none(body.get("vat_number")),
    "bankgiro": _set_or_none(body.get("bankgiro")),
    "plusgiro": _set_or_none(body.get("plusgiro")),
    "bank_account": _set_or_none(body.get("bank_account")),
    "iban": _set_or_none(body.get("iban")),
    "bic": _set_or_none(body.get("bic")),
    "clearing_number": _set_or_none(body.get("clearing_number")),
    "account_number": _set_or_none(body.get("account_number")),
    "default_expense_account": _set_or_none(body.get("default_expense_account")),
    "default_payment_terms": supplier_payment_terms_days(body.get("default_payment_terms")),
    "default_currency": body.get("default_currency") or "SEK",
    "self_billing_agreement_ref": _set_or_none(body.get("self_billing_agreement_ref")),
    "auto_debit": body["auto_debit"] if body.get("auto_debit") is not None else False,
    **({"default_dimensions": default_dimensions} if default_dimensions else {}),
    "notes": _set_or_none(body.get("notes")),
  }


def _duplicate_org_number() -> OperationOutcome:
  """The org number is not echoed: an individual's would be a personnummer."""
  return failure("SUPPLIER_DUPLICATE_ORG_NUMBER", details={"field": "org_number"})


async def create_supplier(ctx: OperationContext, body: dict[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Create one supplier. The dry run answers the row the create would insert; a duplicate org number is
  SUPPLIER_DUPLICATE_ORG_NUMBER on every door."""
  row = _supplier_row(body)
  if "default_dimensions" in row:
    refused = await refuse_unknown_supplier_dimensions(ctx.session, ctx.company_id, row["default_dimensions"])
    if refused:
      return refused
  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview={"default_dimensions": {}, **row})

  inserted = await insert_returning(ctx.session, "suppliers", {**row, "user_id": ctx.user_id, "company_id": ctx.company_id})
  if inserted.error is not None:
    if sqlstate(inserted.error) == "23505":
      return _duplicate_org_number()
    ctx.log.error("supplier insert failed", error=str(inserted.error))
    return failure("SUPPLIER_CREATE_FAILED", error=inserted.error)
  supplier = _record(json_rows(inserted)[0])

  company_id, user_id = str(ctx.company_id), str(ctx.user_id)
  await event_bus.emit(
    event(SupplierCreated(supplier={**supplier, "user_id": user_id, "company_id": company_id}, company_id=company_id, user_id=user_id)), session=ctx.session
  )
  return OperationOutcome(ok=True, data=supplier, created=True)


def _comparable(value: Any) -> Any:
  """'' from a cleared form field means the same as null; a dimension bag (the one object field) compares by its
  normalized entries."""
  if value == "":
    return None
  if isinstance(value, dict):
    return dimensions_bag_key(normalize_line_dimensions({"dimensions": value}))
  return value


async def update_supplier(ctx: OperationContext, supplier_id: str, changes: dict[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Partial update of one supplier. Only the fields sent change; '' clears a text field (null for email and
  default_expense_account), archived_at None un-archives. An archived supplier keeps its identifying fields: changing
  one is refused until it is un-archived. The dry run answers the would-be record with the fields that actually change
  (`changes`, from and to) and whether the payment details move (`payment_details_changed`)."""
  # A non-uuid id can never match a row: 404, not a uuid cast error.
  if UUID_PATTERN.search(supplier_id) is None:
    return failure("SUPPLIER_NOT_FOUND")

  update = {field: changes[field] for field in WRITABLE_FIELDS if field in changes}
  if update.get("default_dimensions"):
    update["default_dimensions"] = normalize_line_dimensions({"dimensions": update["default_dimensions"]})
  if not update:
    return failure("VALIDATION_ERROR", details={"field": "body", "message": "At least one field must be supplied for update."})

  key = {"company_id": ctx.company_id, "id": supplier_id}
  current = await select_rows(ctx.session, "suppliers", key)
  if current.error is not None:
    return failure("SUPPLIER_UPDATE_FAILED", error=current.error)
  if not current.rows:
    return failure("SUPPLIER_NOT_FOUND")
  row = _record(json_rows(current)[0])

  changed = [field for field, value in update.items() if _comparable(row[field]) != _comparable(value)]

  # archived_at can only be sent as None, so its presence is the un-archive.
  if row["archived_at"] and "archived_at" not in update:
    offending_fields = [field for field in changed if field in IDENTIFYING_FIELDS]
    if offending_fields:
      return failure(
        "VALIDATION_ERROR",
        details={
          "field": "archived_at",
          "message": _ARCHIVED_MESSAGE,
          "archived_at": row["archived_at"],
          "offending_fields": offending_fields,
        },
        message_sv=_ARCHIVED_MESSAGE_SV,
      )

  # A new default is judged now, as booking would judge it, not on each invoice that takes it. A bag a form re-sends
  # unchanged is not written: nothing to judge.
  if "default_dimensions" in changed:
    refused = await refuse_unknown_supplier_dimensions(ctx.session, ctx.company_id, update["default_dimensions"])
    if refused:
      return refused
  else:
    update.pop("default_dimensions", None)

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        **row,
        **update,
        "supplier_id": supplier_id,
        "changes": {field: {"from": row[field], "to": update[field]} for field in changed},
        "payment_details_changed": any(field in PAYMENT_FIELDS for field in changed),
      },
    )

  # Only the bag it already has was sent: nothing to write.
  if not update:
    return OperationOutcome(ok=True, data=row)

  # is_active is the legacy flag the dashboard filters still read: it follows every archive and un-archive.
  is_active = {"is_active": True} if "archived_at" in update else {}
  updated = await update_returning(ctx.session, "suppliers", {**update, **is_active}, key)
  if updated.error is not None:
    if sqlstate(updated.error) == "23505":
      return _duplicate_org_number()
    ctx.log.error("supplier update failed", error=str(updated.error))
    return failure("SUPPLIER_UPDATE_FAILED", error=updated.error)
  if not updated.rows:
    return failure("SUPPLIER_NOT_FOUND")

  if "auto_debit" in changed:
    carried = await attempt(
      ctx.session,
      """
        UPDATE supplier_invoices SET auto_debit = :auto_debit
        WHERE company_id = :c AND supplier_id = CAST(:s AS uuid) AND is_credit_note = false AND status = ANY(:statuses)
      """,
      {"auto_debit": update["auto_debit"], "c": ctx.company_id, "s": supplier_id, "statuses": list(UNSETTLED_INVOICE_STATUSES)},
    )
    if carried.error is not None:
      ctx.log.error("supplier auto_debit not carried to open invoices", error=str(carried.error))
      return failure("SUPPLIER_UPDATE_FAILED", error=carried.error)
  return OperationOutcome(ok=True, data=_record(json_rows(updated)[0]))
