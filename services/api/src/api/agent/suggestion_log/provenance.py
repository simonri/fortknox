"""Input hashes of the decision log (port target of src/lib/suggestion-log/provenance.ts, agent.api.26)."""

from typing import Any

from api.common.port_stub import PortStub


def operation_input_hash(*, operation_type: str, params: Any, preview: Any) -> str:
  raise PortStub("src/lib/suggestion-log/provenance.ts:operationInputHash")
