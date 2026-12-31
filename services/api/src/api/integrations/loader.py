"""Load and register the configured integrations (port of src/lib/extensions/loader.ts and of
src/lib/extensions/_generated/extension-list.ts).

Accounted's generator wrote FIRST_PARTY_EXTENSIONS, an import of each enabled extension's entry point in config
order. Here `FIRST_PARTY_ENTRY_POINTS` maps an integration id to its `module:attribute` entry point, and
`first_party_extensions()` imports the enabled ones (api.integrations.catalog) in config order. Each former extension
is a module of its own wave (PLAN 4.8): it adds its line here when it lands, so an enabled id without a line has no
`Extension` yet and is skipped.

`load_extensions()` also sets the context factory the registry builds event-handler contexts with, the other half of
what lib/init.ts did for extensions. Idempotent: safe to call more than once.
"""

import importlib

from api.integrations.catalog import configured_extension_ids
from api.integrations.context_factory import create_extension_context
from api.integrations.registry import extension_registry, set_context_factory
from api.integrations.types import Extension

FIRST_PARTY_ENTRY_POINTS: dict[str, str] = {
  "arcim-migration": "api.migration_providers.extension:arcim_migration_extension",
  "bolagsverket": "api.company_lookup.bolagsverket.extension:bolagsverket_extension",
  "cloud-backup": "api.backup.extension:cloud_backup_extension",
  "document-extraction": "api.documents.extraction_extension:document_extraction_extension",
  "email": "api.mail.email_extension:email_extension",
  "enable-banking": "api.open_banking.extension:enable_banking_extension",
  "invoice-inbox": "api.supplier_invoices.inbox_extension:invoice_inbox_extension",
  "mail": "api.mail.mail_extension:mail_extension",
  "shopify": "api.shopify.extension:shopify_extension",
  "skatteverket": "api.skatteverket.extension:skatteverket_extension",
  "stripe": "api.stripe_payments.extension:stripe_extension",
  "tic": "api.company_lookup.tic.extension:tic_extension",
  "whatsapp-inbox": "api.whatsapp.extension:whatsapp_inbox_extension",
  "woocommerce": "api.woocommerce.extension:woocommerce_extension",
  "zettle": "api.zettle.extension:zettle_extension",
}
"""Integration id -> `api.<module>.<file>:<Extension value>`, one line per ported former extension."""

_loaded = False


def first_party_extensions() -> list[Extension]:
  """FIRST_PARTY_EXTENSIONS: the enabled integrations' Extension values, in config order."""
  extensions: list[Extension] = []
  for extension_id in configured_extension_ids():
    entry_point = FIRST_PARTY_ENTRY_POINTS.get(extension_id)
    if entry_point is None:
      continue
    module_name, attribute = entry_point.split(":", 1)
    extensions.append(getattr(importlib.import_module(module_name), attribute))
  return extensions


def load_extensions() -> None:
  global _loaded
  if _loaded:
    return
  _loaded = True

  set_context_factory(create_extension_context)
  for extension in first_party_extensions():
    extension_registry.register(extension)
