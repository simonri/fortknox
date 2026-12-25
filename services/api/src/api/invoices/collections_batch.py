"""src/lib/collections/batch.ts (invoicing.api.16), in part: what the ladder (collections_autopilot) stages. The rest of the module
(the stored params' schema, the commit's result, removals, the confirmation word) follows with the batch's commit."""

from decimal import Decimal
from typing import Literal, TypedDict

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
