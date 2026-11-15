"""Banking services. Stubs for the parts other modules need before banking is ported (PLAN 4.10)."""

from api.common.port_stub import PortStub


def normalise_swish(value: str | None) -> str:
  raise PortStub("src/lib/payments/swish.ts:normaliseSwish")


def is_valid_swish(normalised: str) -> bool:
  raise PortStub("src/lib/payments/swish.ts:isValidSwish")
