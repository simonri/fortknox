"""Decision receipts read from the decision log (port target of src/lib/suggestion-log/receipts.ts, agent.api.26)."""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub


def parse_decision_receipt(receipt: Mapping[str, Any]) -> Any:
  """DecisionReceiptSchema.parse: the receipt as the schema reads it, raising when it does not fit."""
  raise PortStub("src/lib/suggestion-log/receipts.ts:DecisionReceiptSchema")
