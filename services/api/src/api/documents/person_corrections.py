"""The fields a person corrected on a reading (port of src/lib/documents/person-corrections.ts; PERSON_FIELDS_KEY,
PERSON_FIELD_PATHS, person_field_paths, correction_paths and with_person_fields ported early by documents.delta.02 for
mergeInboxItemFields; the carrying of corrections onto a new reading is documents.api.05's).

The paths a correction names are recorded beside the reading, so a new reading never overwrites them.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, get_args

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
