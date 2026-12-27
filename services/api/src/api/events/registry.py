"""Every event-bus subscription, made once at import time (PLAN 4.5).

Accounted subscribed its core handlers from `ensureInitialized()`, which each route had to remember to call. Here a
module with handlers adds one line below; this module is imported by `api.common.init` (the API app and the worker) and
by the worker's jobs, so a subscription cannot be forgotten.
"""

from api.bookkeeping.reversal_handlers import ACCRUAL_ORIGIN_REVERSAL_CONSUMER, UNLEARN_ON_REVERSAL_CONSUMER
from api.bookkeeping.supplier_invoice_handler import register_supplier_invoice_handler
from api.events.bus import event_bus
from api.events.consumers import subscribe_event_consumers
from api.events.handlers.agent_feedback_relay import AGENT_FEEDBACK_RELAY_CONSUMER
from api.events.handlers.arrival import FORECAST_REALISE_CONSUMER, INBOX_BANK_MATCH_CONSUMER, INBOX_RECEIPT_FOLLOW_CONSUMER
from api.events.handlers.company_deleted_bank_feed import DELETED_COMPANY_BANK_FEEDS_CONSUMER
from api.events.handlers.document_read import register_document_read_handler
from api.events.handlers.event_log import register_event_log_handler
from api.events.outbox import install_event_outbox
from api.skatteverket.handlers import TAX_ACCOUNT_ROW_FOLLOWS_CORRECTION_CONSUMER
from api.supplier_invoices.attest_notify import ATTEST_NOTIFY_CONSUMER
from api.webhooks.handler import register_webhook_handler

_done = False


def register_all() -> None:
  global _done
  if _done:
    return
  _done = True
  # Accounted's order in lib/composition/event-consumers.ts (EVENT_CONSUMERS): supplier-invoice retro match, unlearn on
  # reversal, the tax account row that follows a correction, accrual origin reversal, attest notify, event log, document
  # read, the arrival consumers, the agent feedback relay, the deleted company's bank feeds, webhooks.
  register_supplier_invoice_handler(event_bus)
  subscribe_event_consumers(
    [UNLEARN_ON_REVERSAL_CONSUMER, TAX_ACCOUNT_ROW_FOLLOWS_CORRECTION_CONSUMER, ACCRUAL_ORIGIN_REVERSAL_CONSUMER, ATTEST_NOTIFY_CONSUMER], event_bus
  )
  register_event_log_handler(event_bus)
  register_document_read_handler(event_bus)
  subscribe_event_consumers(
    [
      INBOX_BANK_MATCH_CONSUMER,
      FORECAST_REALISE_CONSUMER,
      INBOX_RECEIPT_FOLLOW_CONSUMER,
      AGENT_FEEDBACK_RELAY_CONSUMER,
      DELETED_COMPANY_BANK_FEEDS_CONSUMER,
    ],
    event_bus,
  )
  register_webhook_handler(event_bus)
  # lib/init's installEventOutbox: the writer the bus hands shadow deliveries to (EVENT_OUTBOX_MODE=shadow).
  install_event_outbox(event_bus)


register_all()
