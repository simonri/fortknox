"""Writing a confirmed customer import (port of src/app/api/import/customers/execute/route.ts).

An individual's personnummer arrives in the org number column; the schema moves it into personal_number, which is stored
encrypted with org_number empty. It is never a match key."""

import time
from collections.abc import Mapping, Sequence
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.rows import SINGLE_ROW_MESSAGE
from api.common.error_messages import get_error_message
from api.common.structured_errors import get_error_entry
from api.customers.default_payment_terms import resolve_default_payment_terms
from api.customers.personal_number_shape import (
  is_org_number_refused_on_individual,
  is_personal_number_org_number_disallowed,
  normalize_rerouted_personal_number,
  org_number_holds_personal_number,
)
from api.customers.protect_personal_number import encrypt_customer_personal_number, mask_customer_row
from api.events.bus import event_bus
from api.events.types import CustomerCreated, event
from api.invoices.due_date import invoice_terms_for
from api.invoices.sync_draft_vat_headers import ChangedCustomer, sync_draft_vat_headers_for_changed_customers
from api.parties.rows import insert_returning, json_rows, select_rows, sqlstate, update_returning
from api.sie.customers.types import CustomerImportError
from api.sie.register_runs import diff_updated_rows, record_register_import_run, snapshot_rows_for_undo
from api.sie.shared.register_match import RegisterMatcher, customer_match_row
from api.sie.shared.stated_fields import StatedTypeAndCountry, TypeAndCountryUpdate, type_and_country_for_update
from api.vat.country_codes import COUNTRY_CONSISTENCY_MESSAGES, check_country_consistency

# How far into the import the draft sync may run ahead of the run record, and how far at all. Past the first the run is
# recorded first, so a slow sync never costs the import its undo; past the second nothing new is started, so the answer
# goes out before the wizard gives up and sends the batch again.
DRAFT_SYNC_BEFORE_RECORD_SECONDS = 240
DRAFT_SYNC_END_SECONDS = 290

_MATCH_COLUMNS = (
  "id, name, customer_number, org_number, email, phone, address_line1, address_line2, postal_code, city, country, "
  + "vat_number, default_payment_terms, notes, customer_type, personal_number"
)
_PLAIN_FIELDS = ("email", "phone", "address_line1", "address_line2", "postal_code", "city", "vat_number")


def now() -> float:
  return time.time()


def _message(code: str) -> str | None:
  entry = get_error_entry(code)
  return entry.message_sv if entry else None


def _type_and_country(row: Mapping[str, Any], customer: Mapping[str, Any]) -> TypeAndCountryUpdate:
  """customerTypeAndCountry: what an update writes of the type and country, or why the row is not imported. The customer
  form's rules are judged on the result, each only when the update touches a field it reads."""
  # The schema moves a personnummer out of org_number when the row reads as a private person.
  file_org_number = row["org_number"] or row["personal_number"]

  def broken_rule(customer_type: str, country: str, writes_type_or_country: bool) -> str | None:
    if writes_type_or_country or row["vat_number"]:
      issue = check_country_consistency(party_type=customer_type, country=country, vat_number=row["vat_number"] or customer["vat_number"])
      if issue:
        return COUNTRY_CONSISTENCY_MESSAGES[issue]["sv"]
    if is_org_number_refused_on_individual(customer_type, file_org_number):
      return _message("CUSTOMER_ORG_NUMBER_ON_INDIVIDUAL")
    # The company's own number is judged only against a type the update changes.
    org_number = file_org_number or (customer["org_number"] if customer_type != customer["customer_type"] else None)
    if is_personal_number_org_number_disallowed(customer_type, org_number):
      return _message("CUSTOMER_ORG_NUMBER_IS_PERSONAL")
    return None

  stated = StatedTypeAndCountry(row["customer_type"], row["customer_type_stated"], row["country"], row["country_stated"])
  return type_and_country_for_update(stated, customer["customer_type"], customer["country"], broken_rule)


def _merged_fields(row: Mapping[str, Any], customer: Mapping[str, Any], update: TypeAndCountryUpdate) -> dict[str, Any]:
  """The fields the file has a value for."""
  merged: dict[str, Any] = {}
  if "type" in update.write:
    merged["customer_type"] = update.write["type"]
  if "country" in update.write:
    merged["country"] = update.write["country"]
  if row["name"]:
    merged["name"] = row["name"]
  if row["customer_number"]:
    merged["customer_number"] = row["customer_number"]
  if merged.get("customer_type", customer["customer_type"]) == "individual":
    # An individual has no org number, so whatever the card carried there goes. A personnummer an earlier import stored
    # there is kept, encrypted, unless the file brings one or the card already holds one.
    stored = customer["org_number"]
    if stored and stored.strip():
      merged["org_number"] = None
    personal_number = row["personal_number"]
    if personal_number is None and not customer["personal_number"] and org_number_holds_personal_number("individual", stored):
      personal_number = normalize_rerouted_personal_number(stored)
    if personal_number:
      merged["personal_number"] = encrypt_customer_personal_number(personal_number)
  # A business's org number may be a personnummer (an enskild firma's): one the schema moved out goes back.
  elif org_number := row["org_number"] or row["personal_number"]:
    merged["org_number"] = org_number
  merged |= {key: row[key] for key in _PLAIN_FIELDS if row[key]}
  if row["default_payment_terms"] is not None:
    merged["default_payment_terms"] = row["default_payment_terms"]
  if row["notes"]:
    merged["notes"] = row["notes"]
  return merged


def _hide_moved_personal_numbers(before: dict[str, dict[str, Any]], updated: Sequence[dict[str, Any]]) -> None:
  """A personnummer the merge moved out of an individual's org_number stays out of the undo record, which would hold it in
  plain text and put it back. The undo restores the card's other fields and leaves it encrypted."""
  for customer in updated:
    previous = before.get(customer["id"])
    if (
      previous is not None
      and previous["customer_type"] == "individual"
      and customer["customer_type"] == "individual"
      and org_number_holds_personal_number("individual", previous["org_number"])
    ):
      before[customer["id"]] = {**previous, "org_number": customer["org_number"], "personal_number": customer["personal_number"]}


async def execute_customer_import(ctx: OperationContext, rows: Sequence[Mapping[str, Any]], *, update_duplicates: bool, started_at: float) -> dict[str, Any]:
  """Import the confirmed rows. A matched customer (register_match.py) is updated with the fields the file has, or skipped,
  as `update_duplicates` says. Answers the result the route sends."""
  session, company_id = ctx.session, ctx.company_id
  before = await snapshot_rows_for_undo(session, company_id, "customers", update_duplicates=update_duplicates)
  existing = await select_rows(session, "customers", {"company_id": company_id}, columns=_MATCH_COLUMNS, order="id")
  if existing.error is not None:
    raise existing.error
  matcher = RegisterMatcher(json_rows(existing))
  default_terms = None
  if any(row["default_payment_terms"] is None for row in rows):
    default_terms = await resolve_default_payment_terms(session, company_id, None)

  created: list[dict[str, Any]] = []
  updated: list[dict[str, Any]] = []
  errors: list[CustomerImportError] = []
  skipped = 0

  def refuse(row: Mapping[str, Any], reason: str) -> None:
    errors.append({"row_index": row["row_index"], "name": row["name"], "reason": reason})

  for row in rows:
    match = matcher.resolve(customer_match_row(row), row.get("confirmed_duplicate_of"))
    if match is not None:
      if not update_duplicates:
        skipped += 1
        continue
      update = _type_and_country(row, match)
      if update.broken is not None:
        refuse(row, update.broken)
        continue
      merged = _merged_fields(row, match, update)
      if not merged:
        skipped += 1
        continue
      written = await update_returning(session, "customers", merged, {"id": match["id"], "company_id": company_id})
      if written.error is not None or not written.rows:
        refuse(row, str(get_error_message(written.error or {"code": "PGRST116", "message": SINGLE_ROW_MESSAGE})))
        continue
      [customer] = json_rows(written)
      updated.append(customer)
      matcher.add(customer)
      continue

    written = await insert_returning(
      session,
      "customers",
      {
        "user_id": ctx.user_id,
        "company_id": company_id,
        "name": row["name"],
        "customer_type": row["customer_type"],
        "customer_number": row["customer_number"] or None,
        **{key: row[key] for key in _PLAIN_FIELDS},
        "country": row["country"] or "SE",
        "org_number": row["org_number"],
        "personal_number": encrypt_customer_personal_number(row["personal_number"]),
        "default_payment_terms": invoice_terms_for(row["default_payment_terms"], default_terms),
        "notes": row["notes"],
      },
    )
    if written.error is not None:
      # A unique violation is a concurrent import's row.
      if sqlstate(written.error) == "23505":
        skipped += 1
      else:
        refuse(row, str(get_error_message(written.error)))
      continue
    [customer] = json_rows(written)
    created.append(customer)
    matcher.add(customer)

  for customer in created:
    # Masked: no listener needs the ciphertext.
    announcement = CustomerCreated(customer=mask_customer_row(customer), company_id=str(company_id), user_id=str(ctx.user_id))
    await event_bus.emit(event(announcement), session=session)

  _hide_moved_personal_numbers(before, updated)

  # A changed type, country or VAT number moves the VAT header of the customer's open drafts, as the customer form does.
  # Before the run is recorded: the undo reads a draft written after it as the customer used since the import.
  changes = [ChangedCustomer(change["id"], change["before"]) for change in diff_updated_rows(before, {c["id"] for c in created}, updated)]
  sync = await sync_draft_vat_headers_for_changed_customers(session, company_id, changes, deadline=started_at + DRAFT_SYNC_BEFORE_RECORD_SECONDS)
  run_id = await record_register_import_run(session, company_id, ctx.user_id, "customers", created=created, updated=updated, before=before, log=ctx.log)
  if sync.unsynced:
    late = await sync_draft_vat_headers_for_changed_customers(session, company_id, sync.unsynced, deadline=started_at + DRAFT_SYNC_END_SECONDS)
    ctx.log.warning(
      "draft VAT sync ran past the import run record",
      registerImportRunId=run_id,
      # Their customers' undo keeps them, as used since the import.
      draftsUpdatedAfterRecord=late.updated,
      # Their open drafts keep the header they had before the import.
      customersNotSynced=[change.id for change in late.unsynced],
    )

  return {"success": not errors, "created": len(created), "updated": len(updated), "skipped": skipped, "failed": len(errors), "errors": errors}
