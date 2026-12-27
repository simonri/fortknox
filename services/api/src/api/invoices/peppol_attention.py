"""What a reader that is not the invoice page says about the latest Peppol delivery (port of
src/lib/invoices/peppol-attention.ts; the page's own copy is apps/web/src/lib/invoices/peppol-attention.ts).

`submission_accepted` means the access point took the document from us. It is not Corner 3 transport and not the
buyer's receipt, and it is not a failure either. Two ages of it read differently:

  unconfirmed  over an hour: news of delivery is normally back by now
  unreported   over a day: the access point is not reporting an outcome back to us, and the buyer is the one who can
               tell, instead of a "not yet" that reads like a delivery that did not happen (crm#1803).
"""

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Literal

from api.auth.dates import js_date_parse

type PeppolDeliveryAttention = Literal["failed", "unconfirmed", "unreported"]

# A delivery that ended without reaching the buyer; sending again stages a new delivery that replaces it.
_FAILED_DELIVERY_STATUSES = frozenset({"failed", "no_route"})
# How long the access point may hold a submission without news of delivery before the page says so.
PEPPOL_UNCONFIRMED_AFTER = timedelta(hours=1)
# After this long without an outcome the wait is no longer the news: the missing report is.
PEPPOL_UNREPORTED_AFTER = timedelta(hours=24)

PEPPOL_OUTCOME_UNREPORTED_HINT = (
  "The access point accepted the invoice but has not reported whether it was delivered. This is not a failure: do not resend. The buyer can confirm receipt."
)


def peppol_delivery_attention(delivery: Mapping[str, Any] | None, read_at: datetime | None) -> PeppolDeliveryAttention | None:
  """`delivery` is a peppol_deliveries row (status, status_at as a datetime or its ISO text)."""
  if delivery is None:
    return None
  if delivery["status"] in _FAILED_DELIVERY_STATUSES:
    return "failed"
  if delivery["status"] != "submission_accepted" or read_at is None:
    return None
  status_at = delivery["status_at"]
  accepted_ms = status_at.timestamp() * 1000 if isinstance(status_at, datetime) else js_date_parse(status_at)
  if accepted_ms is None:
    return None
  held_for = timedelta(milliseconds=read_at.timestamp() * 1000 - accepted_ms)
  if held_for > PEPPOL_UNREPORTED_AFTER:
    return "unreported"
  if held_for > PEPPOL_UNCONFIRMED_AFTER:
    return "unconfirmed"
  return None


def peppol_outcome_unreported(delivery: Mapping[str, Any], read_at: datetime) -> dict[str, Any] | None:
  """The 'unreported' state for the v1 API and the MCP tools, where an agent otherwise sees only the raw
  `submission_accepted` and reads a delivery held for days as one that did not happen (crm#1803). Same rule as the
  page, never a second one."""
  if peppol_delivery_attention(delivery, read_at) != "unreported":
    return None
  return {"outcome_unreported": True, "outcome_hint": PEPPOL_OUTCOME_UNREPORTED_HINT}
