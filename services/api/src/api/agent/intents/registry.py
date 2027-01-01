"""The intents a conversation can be started with (port of src/lib/agent/intents/registry.ts). A new one is a module of this
package, listed here. They are code, not data: a static table."""

from typing import Final

from api.agent.intents.bokslut_step import bokslut_step
from api.agent.intents.general_help import general_help
from api.agent.intents.inbox_bulk_book import inbox_bulk_book
from api.agent.intents.invoice_draft import invoice_draft
from api.agent.intents.kpi_explain import kpi_explain
from api.agent.intents.onboarding_empty import onboarding_empty
from api.agent.intents.settings_help import settings_help
from api.agent.intents.supplier_invoice_review import supplier_invoice_review
from api.agent.intents.transaction_categorization import transaction_categorization
from api.agent.intents.types import AgentIntent
from api.agent.intents.vat_review import vat_review
from api.agent.intents.verifikation_draft import verifikation_draft

INTENTS: Final[tuple[AgentIntent, ...]] = (
  general_help,
  transaction_categorization,
  inbox_bulk_book,
  invoice_draft,
  supplier_invoice_review,
  vat_review,
  bokslut_step,
  verifikation_draft,
  kpi_explain,
  settings_help,
  onboarding_empty,
)


def get_intent(intent_id: str) -> AgentIntent | None:
  """getIntent: the intent of that id, or None for an unknown or a retired one."""
  return next((intent for intent in INTENTS if intent.id == intent_id), None)
