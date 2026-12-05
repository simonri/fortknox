"""Who may book a customer loss (port of src/lib/customer-loss/eligibility.ts, invoicing.api.20).

Stub (PLAN 4.10): invoicing owns the port; the past-due doors test (platform.delta.03) needs it.
"""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub


def customer_loss_menu_visible(invoice: Mapping[str, Any], latest_case: Mapping[str, Any] | None, today: str) -> bool:
  """Whether the kundförlust menu shows for this invoice: a real, owed SEK invoice past its due date, with no open
  case."""
  raise PortStub("src/lib/customer-loss/eligibility.ts:customerLossMenuVisible")
