"""The read-side projection of a verifikat's business event (port of src/lib/posting/project.ts): what kind of event an
entry with no business_events row was, i.e. every entry posted before the posting port and every entry of a producer not
moved onto it yet. History is never backfilled (a link is accepted only to a draft), so this is answered from what the
entry itself says: its source type, its source id and its date.

Only what the row states is projected. Category, party, amounts and the mapping version are not on a verifikat and are
left out rather than guessed; a subject is given only for the source types whose source_id is known to name that record,
and for an imported verifikat (source type import, or the IB an import booked) the import job its import_batch_id names:
that job's one ledger.history_import event stands for every verifikat it wrote, which carry no link of their own.
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Literal, TypedDict

from api.bookkeeping.business_event_link import BusinessEventEntryRole
from api.bookkeeping.posting_kinds import kind_for_source_type
from api.bookkeeping.rows import pg_value
from api.common.handles.registry import HandleType


class BusinessEventSubject(TypedDict):
  type: HandleType
  id: str


class ProjectedBusinessEvent(TypedDict):
  # Distinguishes a projection from a recorded event.
  source: Literal["projection"]
  journal_entry_id: str
  # None for a source type outside the list (a row from a newer schema).
  kind: str | None
  role: BusinessEventEntryRole
  # The verifikat's date: the best a projection has for when it happened.
  occurred_on: str
  subject: BusinessEventSubject | None


# The source types whose source_id is the id of a record with a typed handle, as the generators write them. A storno
# copies its original's source_id but not its type, so it has none.
SUBJECT_TYPE_BY_SOURCE_TYPE: Mapping[str, HandleType] = MappingProxyType(
  {
    "bank_transaction": "transaction",
    "invoice_created": "invoice",
    "invoice_paid": "invoice",
    "invoice_cash_payment": "invoice",
    "credit_note": "invoice",
    "supplier_invoice_registered": "supplier_invoice",
    "supplier_invoice_paid": "supplier_invoice",
    "supplier_invoice_cash_payment": "supplier_invoice",
    "supplier_invoice_privately_paid": "supplier_invoice",
    "supplier_credit_note": "supplier_invoice",
    "expense_claim": "expense_claim",
  }
)

# The source types an import job writes (write_sie_job_entries): its verifikat and its IB. A storno of them, an undo's
# included, is projected as any storno is.
IMPORTED_SOURCE_TYPES = frozenset({"import", "opening_balance"})


def project_business_event(entry: Mapping[str, Any]) -> ProjectedBusinessEvent:
  """projectBusinessEvent, of a verifikat's id, source_type, source_id, entry_date and (when read) import_batch_id."""
  source_type, source_id, import_job = entry["source_type"], entry["source_id"], entry.get("import_batch_id")
  subject_type = SUBJECT_TYPE_BY_SOURCE_TYPE.get(source_type)
  subject: BusinessEventSubject | None = None
  if import_job and source_type in IMPORTED_SOURCE_TYPES:
    subject = {"type": "sie_import", "id": str(import_job)}
  elif subject_type and source_id:
    subject = {"type": subject_type, "id": str(source_id)}
  return {
    "source": "projection",
    "journal_entry_id": str(entry["id"]),
    "kind": kind_for_source_type(source_type),
    "role": "reversal" if source_type == "storno" else "correction" if source_type == "correction" else "produced",
    "occurred_on": pg_value(entry["entry_date"]),
    "subject": subject,
  }
