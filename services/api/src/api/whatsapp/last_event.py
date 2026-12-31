"""Content-free summary of the most recent inbound message on a phone link, for the settings panel (port of
src/extensions/general/whatsapp-inbox/lib/last-event.ts): when we last heard from this number and what happened to that message. A
closed enum derived from processing_status and error_message, so no internal error text reaches the client."""

from typing import Any, Literal

from api.whatsapp.conversation import COMPANY_CHOICE_EXPIRED, STAGED_AWAITING_COMPANY

type LastInboundEventKind = Literal[
  # Done with an inbox item: the receipt landed in Underlag.
  "filed",
  # Done without an item: a command, an answer or a link code.
  "handled",
  "processing",
  # Parked behind the open company question.
  "awaiting_company",
  "duplicate",
  "rate_limited",
  "unsupported",
  # Dropped because the sender paused the channel (stopp).
  "muted",
  # Other deliberate silence (a stale tap, an ignorable type).
  "declined",
  "failed",
]


def summarize_inbound_event(row: dict[str, Any]) -> LastInboundEventKind:
  match row["processing_status"]:
    case "done":
      return "filed" if row["inbox_item_id"] else "handled"
    case "received" | "processing":
      return "processing"
    case "skipped":
      return _skipped(row["error_message"] or "")
    case _:
      return "failed"


def _skipped(reason: str) -> LastInboundEventKind:
  """The markers the webhook and the worker write, by prefix where the writer appends detail."""
  if reason == STAGED_AWAITING_COMPANY:
    return "awaiting_company"
  if reason == COMPANY_CHOICE_EXPIRED:
    return "failed"
  if reason.startswith("Duplicate document"):
    return "duplicate"
  if reason == "Rate limited":
    return "rate_limited"
  if reason.startswith("Unsupported media type"):
    return "unsupported"
  if reason.startswith("Muted"):
    return "muted"
  return "declined"
