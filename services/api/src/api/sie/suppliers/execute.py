"""Writing a confirmed supplier import (port of src/app/api/import/suppliers/execute/route.ts)."""

from collections.abc import Mapping, Sequence
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.rows import SINGLE_ROW_MESSAGE
from api.common.error_messages import get_error_message
from api.common.invariants.org_number import org_number_key
from api.events.bus import event_bus
from api.events.types import SupplierCreated, event
from api.parties.rows import insert_returning, json_rows, select_rows, sqlstate, update_returning
from api.sie.register_runs import record_register_import_run, snapshot_rows_for_undo
from api.sie.shared.register_match import RegisterMatcher
from api.sie.shared.stated_fields import StatedTypeAndCountry, TypeAndCountryWrite, type_and_country_for_update
from api.sie.suppliers.types import SupplierImportError
from api.supplier_invoices.due_date import supplier_payment_terms_days
from api.vat.country_codes import check_country_consistency

_PLAIN_FIELDS = (
  "email",
  "phone",
  "address_line1",
  "address_line2",
  "postal_code",
  "city",
  "vat_number",
  "bankgiro",
  "plusgiro",
  "bank_account",
  "iban",
  "bic",
  "notes",
)


def _stored_org_number(org_number: str | None) -> str | None:
  """The 10-digit key, as every other write path stores it."""
  return org_number_key(org_number) or org_number if org_number else org_number


def _type_and_country(row: Mapping[str, Any], supplier: Mapping[str, Any]) -> TypeAndCountryWrite:
  """What an update writes of the type and country: what the file states, by the customer import's rule judged on whether
  the pair agrees. The supplier register refuses no pair, so one the row's own reading cannot make agree is written as the
  row states it."""

  def broken_rule(supplier_type: str, country: str, writes_type_or_country: bool) -> str | None:
    if not writes_type_or_country:
      return None
    return check_country_consistency(party_type=supplier_type, country=country, vat_number=row["vat_number"] or supplier["vat_number"])

  stated = StatedTypeAndCountry(row["supplier_type"], row["supplier_type_stated"], row["country"], row["country_stated"])
  return type_and_country_for_update(stated, supplier["supplier_type"], supplier["country"], broken_rule).write


def _merged_fields(row: Mapping[str, Any], supplier: Mapping[str, Any]) -> dict[str, Any]:
  """The fields the file has a value for."""
  write = _type_and_country(row, supplier)
  merged: dict[str, Any] = {key: row[key] for key in ("name", *_PLAIN_FIELDS) if row[key]}
  if "type" in write:
    merged["supplier_type"] = write["type"]
  if "country" in write:
    merged["country"] = write["country"]
  if row["org_number"]:
    merged["org_number"] = _stored_org_number(row["org_number"])
  if row["default_payment_terms"] is not None:
    merged["default_payment_terms"] = row["default_payment_terms"]
  if row["default_currency_stated"]:
    merged["default_currency"] = row["default_currency"]
  return merged


async def execute_supplier_import(ctx: OperationContext, rows: Sequence[Mapping[str, Any]], *, update_duplicates: bool) -> dict[str, Any]:
  """Import the confirmed rows. A matched supplier (register_match.py) is updated with the fields the file has, or skipped,
  as `update_duplicates` says. Answers the result the route sends."""
  session, company_id = ctx.session, ctx.company_id
  before = await snapshot_rows_for_undo(session, company_id, "suppliers", update_duplicates=update_duplicates)
  existing = await select_rows(
    session, "suppliers", {"company_id": company_id}, columns="id, name, org_number, email, supplier_type, country, vat_number", order="id"
  )
  if existing.error is not None:
    raise existing.error
  matcher = RegisterMatcher(json_rows(existing))

  created: list[dict[str, Any]] = []
  updated: list[dict[str, Any]] = []
  errors: list[SupplierImportError] = []
  skipped = 0

  def refuse(row: Mapping[str, Any], error: Any) -> None:
    errors.append({"row_index": row["row_index"], "name": row["name"], "reason": str(get_error_message(error))})

  for row in rows:
    match = matcher.resolve(row, row["confirmed_duplicate_of"])
    if match is not None:
      merged = _merged_fields(row, match) if update_duplicates else {}
      if not merged:
        skipped += 1
        continue
      written = await update_returning(session, "suppliers", merged, {"id": match["id"], "company_id": company_id})
      if written.error is not None or not written.rows:
        refuse(row, written.error or {"code": "PGRST116", "message": SINGLE_ROW_MESSAGE})
        continue
      [supplier] = json_rows(written)
      updated.append(supplier)
      matcher.add(supplier)
      continue

    written = await insert_returning(
      session,
      "suppliers",
      {
        "user_id": ctx.user_id,
        "company_id": company_id,
        "name": row["name"],
        "supplier_type": row["supplier_type"],
        **{key: row[key] for key in _PLAIN_FIELDS},
        "country": row["country"] or "SE",
        "org_number": _stored_org_number(row["org_number"]),
        "default_payment_terms": supplier_payment_terms_days(row["default_payment_terms"]),
        "default_currency": row["default_currency"] or "SEK",
      },
    )
    if written.error is not None:
      # A unique violation is a concurrent import's row.
      if sqlstate(written.error) == "23505":
        skipped += 1
      else:
        refuse(row, written.error)
      continue
    [supplier] = json_rows(written)
    created.append(supplier)
    matcher.add(supplier)

  for supplier in created:
    await event_bus.emit(event(SupplierCreated(supplier=supplier, company_id=str(company_id), user_id=str(ctx.user_id))), session=session)
  await record_register_import_run(session, company_id, ctx.user_id, "suppliers", created=created, updated=updated, before=before, log=ctx.log)
  return {"success": not errors, "created": len(created), "updated": len(updated), "skipped": skipped, "failed": len(errors), "errors": errors}
