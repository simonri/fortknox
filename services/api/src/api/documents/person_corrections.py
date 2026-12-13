"""The fields a person corrected on a reading, and the rule that keeps them: a new reading never overwrites a person's
value (port of src/lib/documents/person-corrections.ts; the path helpers ported early by documents.delta.02).

A field correction (merge_inbox_item_fields) records the paths it wrote under extracted_data.personFields, beside the
reading. Every write that replaces the reading wholesale ("Tolka om", the deferred first extraction, an agent's
gnubok_set_inbox_extracted_data) passes its new reading through keep_person_choices, which copies those values and the
person's purchase category onto it.

Pure except keep_stored_person_choices, which reads the row for a writer that has not.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, get_args
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.documents import repository
from api.supplier_invoices.purchase_category_override import keep_person_purchase_category

# The key on the reading that lists the paths a person corrected.
PERSON_FIELDS_KEY = "personFields"

# Every path a field correction can write, in the extraction shape (InvoiceExtractionResult). Anything else under
# personFields is ignored.
type PersonFieldPath = Literal[
  "documentKind",
  "supplier.name",
  "supplier.orgNumber",
  "supplier.vatNumber",
  "supplier.address",
  "supplier.bankgiro",
  "supplier.plusgiro",
  "invoice.invoiceNumber",
  "invoice.invoiceDate",
  "invoice.dueDate",
  "invoice.paymentReference",
  "invoice.creditedInvoiceNumber",
  "invoice.currency",
  "totals.subtotal",
  "totals.vatAmount",
  "totals.total",
]

PERSON_FIELD_PATHS: tuple[PersonFieldPath, ...] = get_args(PersonFieldPath.__value__)

_KNOWN_PATHS: frozenset[str] = frozenset(PERSON_FIELD_PATHS)


def person_field_paths(reading: object) -> list[PersonFieldPath]:
  """The paths a person corrected on this reading, in PERSON_FIELD_PATHS order."""
  if not isinstance(reading, dict):
    return []
  stored = reading.get(PERSON_FIELDS_KEY)
  if not isinstance(stored, list):
    return []
  held = {p for p in stored if isinstance(p, str) and p in _KNOWN_PATHS}
  return [p for p in PERSON_FIELD_PATHS if p in held]


def correction_paths(body: Mapping[str, Any]) -> list[PersonFieldPath]:
  """The paths a field correction writes: every key it names, a null (a cleared field) included. `body` holds only the
  keys the correction named."""
  named: set[str] = set()
  if "documentKind" in body:
    named.add("documentKind")
  for group in ("supplier", "invoice", "totals"):
    fields = body.get(group)
    if not isinstance(fields, dict):
      continue
    named.update(f"{group}.{key}" for key in fields)
  return [p for p in PERSON_FIELD_PATHS if p in named]


def with_person_fields(reading: dict[str, Any], paths: Sequence[PersonFieldPath]) -> dict[str, Any]:
  """The reading with `paths` added to the ones a person already corrected. Pure."""
  if not paths:
    return reading
  union = {*person_field_paths(reading), *paths}
  return {**reading, PERSON_FIELDS_KEY: [p for p in PERSON_FIELD_PATHS if p in union]}


def _value_at(reading: dict[str, Any], path: PersonFieldPath) -> tuple[bool, Any]:
  group, _, key = path.partition(".")
  if not key:
    return (group in reading, reading.get(group))
  parent = reading.get(group)
  return (True, parent[key]) if isinstance(parent, dict) and key in parent else (False, None)


def keep_person_corrections(previous: object, next_: dict[str, Any]) -> dict[str, Any]:
  """The replacement reading with every value a person corrected on the previous reading copied over, and the list of
  those paths kept. A hand-set total stays a verified total (totalSource null) and the amount due (no prepaidAmount).
  Pure; the replacement itself is answered when nothing was corrected."""
  paths = person_field_paths(previous)
  if not paths or not isinstance(previous, dict):
    return next_
  out: dict[str, Any] = {**next_}
  kept: list[PersonFieldPath] = []
  for path in paths:
    held, value = _value_at(previous, path)
    if not held:
      continue
    group, _, key = path.partition(".")
    if not key:
      out[group] = value
    else:
      out[group] = {**(out[group] if isinstance(out.get(group), dict) else {}), key: value}
    kept.append(path)
  if "totals.total" in kept:
    out["totalSource"] = None
    # A person's total is the amount due (merge_inbox_item_fields): a new reading's prepaid deduction does not apply.
    totals = out.get("totals")
    if isinstance(totals, dict) and totals.get("prepaidAmount") is not None:
      out["totals"] = {**totals, "prepaidAmount": None}
  return with_person_fields(out, kept)


def keep_person_choices(previous: object, next_: dict[str, Any]) -> dict[str, Any]:
  """Everything a person decided on the previous reading, carried onto its replacement: the corrected fields and the
  purchase category. Pure."""
  return keep_person_corrections(previous, keep_person_purchase_category(previous, next_))


def carried_person_fields(previous: object) -> bool:
  """Whether keep_person_choices carried a corrected field onto the replacement."""
  return len(person_field_paths(previous)) > 0


async def keep_stored_person_choices(
  session: AsyncSession, item_id: str, company_id: UUID | str, next_: dict[str, Any]
) -> tuple[dict[str, Any], bool]:
  """keep_person_choices for a writer that has not read the row: reads the item's current reading first, answering
  (reading, carried_fields). A failed read carries nothing (the replacement goes through as before) rather than failing
  the extraction."""
  try:
    read = await repository.fetch(
      session,
      "SELECT extracted_data FROM invoice_inbox_items WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)",
      {"id": item_id, "c": str(company_id)},
    )
    if read.error is not None:
      return (next_, False)
    previous = read.first.get("extracted_data") if read.first else None
    return (keep_person_choices(previous, next_), carried_person_fields(previous))
  except PortStub:
    raise
  except Exception:
    return (next_, False)
