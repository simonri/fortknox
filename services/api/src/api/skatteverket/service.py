"""Skatteverket services. Stubs for the parts other modules need before skatteverket is ported (PLAN 4.10)."""

from api.common.port_stub import PortStub
from api.companies.service import EntityType


def format_redovisare(org_number: str, entity_type: EntityType) -> str:
  """The SRU/eSKD 12-digit redovisare identity of an org number (via api.common.invariants.to_redovisare12)."""
  raise PortStub("src/lib/skatteverket/format.ts:formatRedovisare")
