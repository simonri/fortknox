"""Customer services. Stubs for the parts other modules need before parties is ported (PLAN 4.10).

PERSONAL_NUMBER_INPUT_RE is a stub too: its JS source is copied verbatim so that request schemas built on it
(lib/api/schemas.ts) import; the parties executor replaces it with the real port and closes the stub row.
"""

from api.common.port_stub import PortStub

# src/lib/customers/mask-personal-number.ts:PERSONAL_NUMBER_INPUT_RE (stub: JS source copied verbatim)
PERSONAL_NUMBER_INPUT_RE = r"^(?:(?:\d{6}|\d{8})[-+]?\d{4}|\*{8}-(?:\d{4}|\?{4}))$"


def is_personal_number_org_number_disallowed(customer_type: str | None, org_number: str | None) -> bool:
  raise PortStub("src/lib/customers/personal-number-shape.ts:isPersonalNumberOrgNumberDisallowed")


def org_number_holds_personal_number(customer_type: str | None, org_number: str | None) -> bool:
  raise PortStub("src/lib/customers/personal-number-shape.ts:orgNumberHoldsPersonalNumber")


def normalize_rerouted_personal_number(org_number: str) -> str:
  raise PortStub("src/lib/customers/personal-number-shape.ts:normalizeReroutedPersonalNumber")


def personal_number_digits(value: str) -> str:
  raise PortStub("src/lib/customers/personal-number-shape.ts:personalNumberDigits")
