"""The steps a handover to collection may start with (port of src/lib/collections/start-step.ts, invoicing.api.20, early).

The provider charges the customer a reminder fee on every reminder it sends, and lag (1981:739) 2 § allows that fee only when
it was agreed no later than when the debt arose. Until the provider can leave the fee off per claim, an invoice without an
agreed reminder fee starts at the inkassokrav, whose fee needs no agreement (Accounted's product decision 2026-10-20).
"""

from collections.abc import Sequence
from typing import Literal

CollectionsStartStep = Literal["reminder", "collection"]


def start_steps_for(offered: Sequence[CollectionsStartStep], reminder_fee_agreed: bool) -> list[CollectionsStartStep]:
  return list(offered) if reminder_fee_agreed else [step for step in offered if step != "reminder"]


def resolve_start_step(preferred: CollectionsStartStep, steps: Sequence[CollectionsStartStep]) -> CollectionsStartStep | None:
  """The step a handover starts with when nobody chose one: the company's default when the invoice may start there, else the
  first allowed step."""
  if preferred in steps:
    return preferred
  return steps[0] if steps else None


def start_step_refusal_code(step: CollectionsStartStep, reminder_fee_agreed: bool) -> str:
  if step == "reminder" and not reminder_fee_agreed:
    return "COLLECTION_REMINDER_FEE_NOT_AGREED"
  return "COLLECTION_START_STEP_UNAVAILABLE"
