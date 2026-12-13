"""The server half of the Inkorg's view of the inbox items (port of src/lib/inkorg/items.ts, documents.api.06; the
whole file, verbatim, is apps/web/src/lib/inkorg/items.ts).

GET /extensions/ext/invoice-inbox/items (purchasing's invoice-inbox route) reads two things from it: the wire values
UnderlagStatus and ReadingRetry it derives per row, and inbox_scope, the cut `?scope=inbox` answers. inbox_scope reads
the door of an item, the mailbox provider and whether the item is still in the inbox, so those come along.

Rows are dicts (a wire row or a table row alike); a missing key reads as the TS's undefined. Pure.
"""

import time
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal, TypedDict

from api.auth.dates import js_date_parse
from api.documents.inbox_item_state import is_inbox_item_unbooked
from api.documents.intake_sources import INTAKE_SOURCE_IDS, IntakeSourceId, intake_source_for_inbox_item

# Whether the item's own underlag reached the verifikat that books its matched transaction (#1548). The list route
# derives it; None when there is nothing to derive.
type UnderlagStatus = Literal["anchored", "unlinked", "unlinked_locked", "anchored_elsewhere", "unknown"]

# Where an empty reading stands when the AI provider could not take the call (its document is stamped
# failed:provider_unavailable): the inbox sweep reads it again within a quarter of an hour (scheduled) or within two
# hours (scheduled_later, after one retry), or no automatic reading is coming (exhausted: the attempts are used up, or
# the item is older than the retry window). The list route derives it; None for any other reading.
type ReadingRetry = Literal["scheduled", "scheduled_later", "exhausted"]

# A mailbox provider as an item's channel context names it.
type InboxMailProvider = Literal["gmail", "microsoft"]

# How long an item Arkiv took out of the inbox is still named in the view it left: long enough to notice.
ROUTED_AWAY_NOTICE_MS = 7 * 24 * 60 * 60 * 1000


class InboxScope(TypedDict):
  items: list[dict[str, Any]]
  doors: list[IntakeSourceId]
  mail_provider: InboxMailProvider | None


def _routed_away(item: dict[str, Any]) -> bool:
  """Arkiv took it: classified as something not booked from the inbox. It left the queue for its own page."""
  return bool(item.get("routed_to_arkiv_at"))


def _parse_ms(value: Any) -> float | None:
  """Date.parse of the column: None where the TS read NaN."""
  if isinstance(value, datetime):
    return value.timestamp() * 1000
  if not value:
    return None
  return js_date_parse(str(value))


def _channel_context(item: dict[str, Any]) -> Any:
  return item.get("channel_context")


def door_of(item: dict[str, Any]) -> IntakeSourceId:
  """The door the item came through, by the one vocabulary (lib/intake/sources.ts)."""
  return intake_source_for_inbox_item({"source": item.get("source"), "channel_context": _channel_context(item) or None}) or "upload"


def mail_provider_of(items: Sequence[dict[str, Any]]) -> InboxMailProvider | None:
  """The connected mailbox's provider, read off its newest item that says (Gmail unless one says Microsoft)."""
  for item in items:
    context = _channel_context(item)
    provider = context.get("mail_provider") if isinstance(context, dict) else None
    if door_of(item) == "mailbox" and provider:
      return provider
  return None


def inbox_scope(items: Sequence[dict[str, Any]], now: float | None = None) -> InboxScope:
  """The part of a company's whole inbox list the Inkorg shows (GET /items?scope=inbox). What the page reads off it:
    - the items still in the inbox (the queues and counts), companion receipts included (they ride on their invoice's
      row);
    - the items Arkiv took within the notice window (recentlyRoutedAway);
    - the other half of every pair among those, booked or not (companionOf);
    - which doors were ever used (doorsInUse lists a door whose items are all handled) and the mailbox provider, which
      the answer carries apart.
  The pairing and the other readings are worked out on the whole list before this cut, so every kept row reads as it
  did. `now` is milliseconds since the epoch (Date.now())."""
  at = time.time() * 1000 if now is None else now
  keep: set[Any] = set()
  for item in items:
    left = _parse_ms(item.get("routed_to_arkiv_at"))
    routed_recently = left is not None and at - left <= ROUTED_AWAY_NOTICE_MS
    if is_inbox_item_unbooked(item) or routed_recently:
      keep.add(item["id"])
  for item in items:
    pairing = item.get("pairing")
    if item["id"] not in keep or not pairing:
      continue
    role = pairing.get("role")
    partner = pairing.get("receipt_item_id") if role == "invoice" else pairing.get("invoice_item_id") if role == "receipt" else pairing.get("booked_item_id")
    if partner:
      keep.add(partner)
  used = {door_of(item) for item in items if not _routed_away(item)}
  return {
    "items": [item for item in items if item["id"] in keep],
    "doors": [door for door in INTAKE_SOURCE_IDS if door in used],
    "mail_provider": mail_provider_of(items),
  }
