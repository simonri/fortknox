"""The event types a webhook subscription receives (migration 20261016001000_webhooks_event_types): one or more
catalogue types in `event_types`. The v1 create and update bodies take that list and, for clients written before it,
still the single `event_type`. Both routes go through this module so they resolve the two fields the same way.

Stored: `event_types` is the list, `event_type` its first entry, which is what every reader of the single column (and
the database CHECK that it is listed) expects.
"""

from typing import Annotated, Any, Literal, Protocol

from api.common.zod import RefineCtx, max_len, min_len
from api.webhooks.public_events import PUBLIC_WEBHOOK_EVENTS

WebhookEventTypeSchema: Any = Literal.__getitem__(PUBLIC_WEBHOOK_EVENTS)
"""One deliverable event type, from the public catalogue (z.enum(PUBLIC_WEBHOOK_EVENTS))."""

WebhookEventTypeListSchema: Any = Annotated[list[WebhookEventTypeSchema], min_len(1), max_len(len(PUBLIC_WEBHOOK_EVENTS))]
"""One or more deliverable event types; duplicates are collapsed when stored."""


class WebhookEventTypeFields(Protocol):
  @property
  def event_type(self) -> str | None: ...

  @property
  def event_types(self) -> list[str] | None: ...


def refine_webhook_event_type_fields(value: WebhookEventTypeFields, ctx: RefineCtx) -> None:
  """Body refinement: when a client sends both fields, `event_type` must be one of `event_types`. A contradiction is
  refused rather than guessed at."""
  # An empty list is truthy in JS: `event_types: []` with an `event_type` is a contradiction too.
  if value.event_type and value.event_types is not None and value.event_type not in value.event_types:
    ctx.add("event_type must be one of event_types when both are sent. Send event_types alone.", ["event_type"])


def resolve_webhook_event_types(value: WebhookEventTypeFields) -> list[str] | None:
  """The list to store: `event_types` with duplicates collapsed (first occurrence kept), else `[event_type]`. None
  when the body sent neither."""
  if value.event_types:
    return list(dict.fromkeys(value.event_types))
  if value.event_type:
    return [value.event_type]
  return None
