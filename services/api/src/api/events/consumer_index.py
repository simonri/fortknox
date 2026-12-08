"""Which event consumers react to which event type, as data (port of src/lib/events/consumer-index.ts).

The consumer ids are Accounted's EVENT_CONSUMERS (lib/composition/event-consumers.ts) and one per extension with event
handlers (`ext:<id>`), per event type in dispatch order. The event bus reads it to know which consumers an event is
enqueued for in the event outbox, without importing a single handler. Kept by hand, beside the subscriptions it
describes (subscriptions.fixture.json).

Also here, because the bus reads them: EVENT_OUTBOX_MODE (event_outbox_mode) and the per-consumer delivery switches
(event_delivery), as FORTKNOX_EVENT_OUTBOX_MODE and FORTKNOX_EVENT_DELIVERY_* (api.settings).
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal

from api.integrations.catalog import configured_extension_ids
from api.settings import settings

EVENT_CONSUMER_INDEX: Mapping[str, tuple[str, ...]] = MappingProxyType(
  {
    "agent.feedback": ("event-log", "agent-feedback-relay"),
    "agi.generated": ("event-log", "webhooks"),
    "article.deleted": ("event-log",),
    "bank_connection.account_selection_changed": ("event-log",),
    "bank_connection.consent_denied": ("event-log",),
    "bank_connection.consent_granted": ("event-log",),
    "bank_connection.finalize_failed": ("event-log",),
    "bank_connection.revoked": ("event-log",),
    "bank_connection.superseded": ("event-log",),
    "bank_connection.sync_failed": ("event-log",),
    "company.accounting_framework_changed": ("event-log",),
    "company.deleted": ("deleted-company-bank-feeds",),
    "company_question.answered": ("event-log", "webhooks", "ext:whatsapp-inbox"),
    "company_question.closed": ("event-log", "webhooks", "ext:whatsapp-inbox"),
    "company_question.filed": ("event-log", "webhooks", "ext:whatsapp-inbox"),
    "company_question.prepared": ("event-log", "webhooks", "ext:whatsapp-inbox"),
    "company_question.reopened": ("event-log", "webhooks"),
    "credit_note.created": ("event-log", "webhooks", "ext:stripe"),
    "customer.created": ("event-log", "webhooks"),
    "dimension_value.archived": ("event-log", "webhooks"),
    "dimension_value.created": ("event-log", "webhooks"),
    "dimension_value.renamed": ("event-log", "webhooks"),
    "dimension_value.unarchived": ("event-log", "webhooks"),
    "document.accessed": ("event-log",),
    "document.classified": ("ext:invoice-inbox",),
    "document.deleted": ("event-log",),
    "document.uploaded": ("event-log", "document-read", "webhooks", "ext:document-extraction"),
    "employee.created": ("suggestion-detectors",),
    "invoice.cancelled": ("event-log",),
    "invoice.created": ("event-log", "webhooks"),
    "invoice.draft_deleted": ("event-log",),
    "invoice.match_confirmed": ("event-log",),
    "invoice.paid": ("event-log", "webhooks", "ext:stripe"),
    "invoice.sent": ("event-log", "webhooks"),
    "invoice.uncredited": ("event-log",),
    "journal_entry.committed": ("event-log", "webhooks"),
    "journal_entry.corrected": ("unlearn-on-reversal", "tax-account-row-follows-correction", "event-log", "webhooks"),
    "journal_entry.reversed": ("unlearn-on-reversal", "accrual-origin-reversal", "event-log", "webhooks"),
    "mcp.next_hint_followed": ("event-log",),
    "mcp.resource_read": ("event-log",),
    "mcp.skill_loaded": ("event-log",),
    "mcp.skill_not_found": ("event-log",),
    "mcp.tool_called": ("event-log",),
    "mcp.tool_searched": ("event-log",),
    "mcp.tools_list_called": ("event-log",),
    "mcp.workflow_started": ("event-log",),
    "period.lock_date_changed": ("event-log", "webhooks"),
    "period.locked": ("event-log", "webhooks"),
    "period.unlocked": ("event-log", "webhooks"),
    "period.year_closed": ("event-log", "webhooks"),
    "pos.connected": ("suggestion-detectors",),
    "reconciliation.matched": ("event-log", "webhooks"),
    "reconciliation.reopened": ("event-log", "webhooks"),
    "reconciliation.signed_off": ("event-log", "webhooks"),
    "reconciliation.unmatched": ("event-log", "webhooks"),
    "salary_run.approved": ("event-log", "webhooks"),
    "salary_run.booked": ("event-log", "webhooks"),
    "salary_run.created": ("event-log", "webhooks"),
    "shopify.connected": ("suggestion-detectors",),
    "signing.cancelled": ("event-log",),
    "signing.completed": ("event-log", "webhooks"),
    "signing.declined": ("event-log", "webhooks"),
    "signing.requested": ("event-log",),
    "signing.signer_signed": ("event-log", "webhooks"),
    "supplier.created": ("event-log", "webhooks"),
    "supplier_invoice.approved": ("supplier-invoice-retro-match", "event-log", "webhooks"),
    "supplier_invoice.confirmed": ("event-log",),
    "supplier_invoice.credited": ("event-log", "webhooks"),
    "supplier_invoice.match_confirmed": ("event-log", "inbox-receipt-follow"),
    "supplier_invoice.paid": ("event-log", "webhooks"),
    "supplier_invoice.registered": ("supplier-invoice-retro-match", "attest-notify", "event-log", "webhooks", "suggestion-detectors"),
    "supplier_invoice.uncredited": ("event-log", "webhooks"),
    "transaction.categorized": ("event-log", "webhooks", "suggestion-detectors"),
    "transaction.reconciled": ("event-log", "webhooks"),
    "transaction.synced": ("event-log", "inbox-bank-match", "forecast-realise"),
    "woocommerce.connected": ("suggestion-detectors",),
    "zettle.connected": ("suggestion-detectors",),
  }
)

INLINE_ONLY_CONSUMERS: frozenset[str] = frozenset({"event-log"})
"""Consumers that run inline in the emitting request for good and are never delivered from the outbox: event_log
persistence stays synchronous (it is what GET /events serves the moment the request answers)."""


def outbox_consumer_ids(event_type: str) -> tuple[str, ...]:
  """The consumers an event of this type is enqueued for in the outbox: the index's consumers without the inline-only
  ones and without the consumers of integrations this installation does not run. Empty for a type no such consumer
  reacts to."""
  enabled = set(configured_extension_ids())
  return tuple(
    consumer_id
    for consumer_id in EVENT_CONSUMER_INDEX.get(event_type, ())
    if consumer_id not in INLINE_ONLY_CONSUMERS and (not consumer_id.startswith("ext:") or consumer_id[4:] in enabled)
  )


def is_indexed_consumer(event_type: str, consumer_id: str) -> bool:
  """Whether the index lists this consumer for this event type (integrations not filtered)."""
  return consumer_id in EVENT_CONSUMER_INDEX.get(event_type, ())


type EventOutboxMode = Literal["off", "shadow"]


def event_outbox_mode() -> EventOutboxMode:
  """FORTKNOX_EVENT_OUTBOX_MODE (Accounted's EVENT_OUTBOX_MODE):

  - off (the default, also for an unset or unknown value): the outbox is not touched; every consumer runs inline.
  - shadow: every consumer still runs inline; the bus also enqueues each event for its outbox consumers after the
    handlers settled. The exception is a consumer whose own switch says outbox (event_delivery): it is deferred to the
    outbox instead of run inline.

  Read on every call."""
  return "shadow" if (settings.EVENT_OUTBOX_MODE or "").strip().lower() == "shadow" else "off"


ASYNC_CONSUMER_SWITCHES: Mapping[str, str] = MappingProxyType({"webhooks": "EVENT_DELIVERY_WEBHOOKS"})
"""The consumers that can be delivered from the outbox instead of inline, each with the setting that switches it
(FORTKNOX_ + the name). Webhooks only."""

type EventDelivery = Literal["inline", "outbox"]


def event_delivery(consumer_id: str) -> EventDelivery:
  """A consumer's delivery switch, FORTKNOX_EVENT_DELIVERY_<CONSUMER>: `outbox` defers the consumer to the outbox
  when the outbox mode is shadow; anything else (and every consumer without a switch) is `inline`. Read on every call:
  the bus decides per event, on the instance that emits it."""
  name = ASYNC_CONSUMER_SWITCHES.get(consumer_id)
  if name is None:
    return "inline"
  value = getattr(settings, name, None)
  return "outbox" if isinstance(value, str) and value.strip().lower() == "outbox" else "inline"


def outbox_switched_consumer_ids() -> list[str]:
  """The consumers whose switch says outbox, whatever the outbox mode."""
  return [consumer_id for consumer_id in ASYNC_CONSUMER_SWITCHES if event_delivery(consumer_id) == "outbox"]
