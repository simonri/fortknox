"""How a provider's supplier invoice is matched to a stored row when a repair pass joins the two (port of
src/extensions/general/arcim-migration/lib/supplier-invoice-identity.ts, and of joinKey and uniqueByKey of
relink-registration-vouchers.ts, ported early by import_export.api.04; the import itself matches inside
commit_provider_migration_records).

Fortnox numbers every supplier invoice itself (löpnummer, the record id), apart from the number the supplier printed. An
invoice imported from Fortnox keeps the löpnummer in `fortnox_number`, and a row imported before that column holds it as
its supplier number. The supplier number alone never identifies a Fortnox record: suppliers reuse one (crm#1039)."""

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.js_error import js_trim


def listed_match_number(provider: str, dto: Mapping[str, Any]) -> str | None:
  """The number a listed provider invoice is matched to a stored row on: the löpnummer for a Fortnox record, the
  supplier's number for any other."""
  return (js_trim(dto.get("id") or "") if provider == "fortnox" else "") or dto.get("invoiceNumber")


def stored_match_number(provider: str, row: Mapping[str, Any]) -> str | None:
  """The number a stored row is matched to a listed provider invoice on."""
  number = row.get("fortnox_number") if provider == "fortnox" else None
  return row["supplier_invoice_number"] if number is None else number


def join_key(number: str | None, day: str | None) -> str | None:
  """ "number::YYYY-MM-DD", or None: a date that does not start like an ISO date joins nothing."""
  if not number or not day:
    return None
  return f"{number}::{day[:10]}" if is_iso_date_shaped(day[:10]) else None


def unique_by_key[T](rows: Iterable[T], key_of: Callable[[T], str | None]) -> dict[str, T]:
  """The rows by key, without the keys seen more than once: those are never joined on."""
  unique: dict[str, T] = {}
  repeated: set[str] = set()
  for row in rows:
    key = key_of(row)
    if not key:
      continue
    if key in unique or key in repeated:
      unique.pop(key, None)
      repeated.add(key)
    else:
      unique[key] = row
  return unique
