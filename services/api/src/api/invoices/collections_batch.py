"""The daily collections batch (port of src/lib/collections/batch.ts): the shape of the one staged pending operation a company gets
per day, shared by the cron that stages it (collections_autopilot), the commit (collections_batch_commit) and the review route
(/pending-operations/{id}/items).

Nothing in the batch reaches a customer before an administrator approved it in the web UI: no timer, no auto-approve, no "send
unless stopped"."""

from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal, TypedDict

from api.common.api_schemas._shared import IsoDate, Uuid
from api.common.zod import ZBool, ZMoney, ZodModel, ZString, js_trim

COLLECTIONS_BATCH_TYPE = "collections_daily_batch"

type BatchItemKind = Literal["open", "start", "approve_step"]

type BatchExcludedReason = Literal[
  # The account the customer pays to was not synced in the last 24 hours (or none is connected).
  "bank_stale",
  # An unbooked incoming payment may be this invoice's.
  "candidates",
  # Created in an earlier system: only a person hands it over, from the invoice.
  "imported",
  # Nothing shows the customer received the invoice.
  "not_delivered",
  # The customer answered a reminder (disputed or says paid).
  "response",
  # Below the company's minimum amount for collection.
  "below_minimum",
  # The customer is marked "Skicka aldrig till inkasso".
  "customer_excluded",
  # Any other requirement the invoice fails (block names it).
  "ineligible",
]


class BatchItem(TypedDict):
  kind: BatchItemKind
  invoice_id: str
  invoice_number: str | None
  customer_name: str | None
  due_date: str | None
  case_id: str | None
  remaining_amount: Decimal
  start_step: str | None
  decision_kind: str | None
  reminder_fee_agreed: bool | None
  bank_check: Literal["pass"]


class BatchExcluded(TypedDict):
  kind: BatchItemKind
  invoice_id: str
  invoice_number: str | None
  customer_name: str | None
  due_date: str | None
  reason: BatchExcludedReason
  # The eligibility check that failed, for 'ineligible'.
  block: str | None


type BatchSkipReason = Literal["changed", "bank", "ineligible", "connector", "error"]
"""Why an approved item was not sent: the amount changed, a new payment or a stale bank, no longer eligible, the provider did not
answer, or an error of our own."""


class BatchItemSchema(ZodModel):
  kind: BatchItemKind
  invoice_id: Uuid
  # The open case for start and approve_step; None for open (its case id is derived at commit).
  case_id: Uuid | None
  invoice_number: ZString | None
  customer_name: ZString | None
  due_date: IsoDate
  # What is still owed (the customer's share) when the batch was staged; a change skips the item.
  remaining_amount: ZMoney
  # Where the provider begins (open, start); None for approve_step.
  start_step: Literal["reminder", "collection"] | None
  # The decision an approve_step item answers.
  decision_kind: Literal["approve_reminder", "approve_collection_notice"] | None
  # A reminder fee agreed for this invoice; None where it does not apply (approve_step).
  reminder_fee_agreed: ZBool | None
  # Only items whose bank check passed are staged.
  bank_check: Literal["pass"]


class BatchExcludedSchema(ZodModel):
  kind: BatchItemKind
  invoice_id: Uuid
  invoice_number: ZString | None
  customer_name: ZString | None
  due_date: IsoDate | None
  reason: BatchExcludedReason
  block: ZString | None


class BatchParamsSchema(ZodModel):
  # The day the batch was gathered (Europe/Stockholm).
  batch_date: IsoDate
  connection_id: Uuid
  items: list[BatchItemSchema]
  excluded: list[BatchExcludedSchema]


def batch_skip_reason(code: str, details: Mapping[str, Any] | None = None, *, upstream: bool = False) -> BatchSkipReason:
  """The one reason a refused item was skipped for. A payment meanwhile, an unreported payment or a stale bank all read "Ny
  inbetalning eller inaktuell bank"; the provider's own failure reads as the provider not answering; everything else no longer
  meets the requirements."""
  # The case no longer offers the step: it moved on since the morning.
  if code == "CONNECTOR_COLLECTIONS_ACTION_UNAVAILABLE":
    return "ineligible"
  if upstream:
    return "connector"
  match code:
    case "COLLECTION_REMAINING_CHANGED":
      return "changed"
    case "COLLECTION_BANK_CANDIDATES" | "COLLECTION_BANK_STALE" | "COLLECTION_PAYMENT_NOT_REPORTED":
      return "bank"
    case "COLLECTION_ATTESTATION_REQUIRED":
      return "bank" if details and details.get("attestations") == ["bank"] else "ineligible"
    case "COLLECTIONS_UNAVAILABLE":
      return "connector"
    case "INTERNAL_ERROR":
      return "error"
    case _:
      return "ineligible"


def remaining_batch_items[Item: Mapping[str, Any]](items: Iterable[Item], removals: Iterable[Mapping[str, Any]]) -> list[Item]:
  """The staged items less the ones an administrator took out ("Bocka ur dem du inte vill skicka"; {invoice_id, kind}). The staged
  params are frozen and removals live beside them, so nothing can be added to a batch after it was staged."""
  out = {(r["kind"], r["invoice_id"]) for r in removals}
  return [item for item in items if (item["kind"], item["invoice_id"]) not in out]


BATCH_CONFIRMATION_WORD = "skicka"
"""The word an administrator types to approve a batch."""


def batch_confirmation_matches(typed: str) -> bool:
  return js_trim(typed).lower() == BATCH_CONFIRMATION_WORD


class CollectionWorkCounts(TypedDict):
  decision: int
  batchReady: int


def collection_work_counts(
  decision_case_ids: Sequence[str], batch_items: Iterable[Mapping[str, Any]], removals: Iterable[Mapping[str, Any]]
) -> CollectionWorkCounts:
  """The two collections rows of Att göra count an invoice once. A decision the pending batch proposes (an approve_step item still
  in it) belongs to the batch row: approving the batch sends it. The decision row counts the cases waiting for a decision outside
  the batch (a dispute, the customer's "already paid", or a step taken out of the batch, which goes back to it)."""
  remaining = remaining_batch_items(batch_items, removals)
  proposed = {item["case_id"] for item in remaining if item["kind"] == "approve_step"}
  return {"decision": sum(case_id not in proposed for case_id in decision_case_ids), "batchReady": len(remaining)}
