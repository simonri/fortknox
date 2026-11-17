"""Every event-bus subscription, made once at import time (PLAN 4.5).

Accounted subscribed its core handlers from `ensureInitialized()`, which each route had to remember to call. Here a
module with handlers adds one line below; this module is imported by `api.common.init` (the API app and the worker) and
by the worker's jobs, so a subscription cannot be forgotten.
"""

from api.bookkeeping.supplier_invoice_handler import register_supplier_invoice_handler
from api.events.bus import event_bus
from api.events.handlers.document_read import register_document_read_handler
from api.events.handlers.event_log import register_event_log_handler
from api.webhooks.handler import register_webhook_handler

_done = False


def register_all() -> None:
  global _done
  if _done:
    return
  _done = True
  # Accounted's order in lib/init.ts: supplier-invoice retro match, event log, document read, webhooks.
  register_supplier_invoice_handler(event_bus)
  register_event_log_handler(event_bus)
  register_document_read_handler(event_bus)
  register_webhook_handler(event_bus)


register_all()
