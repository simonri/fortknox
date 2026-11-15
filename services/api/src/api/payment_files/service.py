"""Payment file services. Stubs for the parts other modules need before purchasing is ported (PLAN 4.10)."""

from api.common.port_stub import PortStub


def luhn_validate(number: str) -> bool:
  """True when the last digit of `number` is the Luhn (mod-10) check digit of the rest."""
  raise PortStub("src/lib/bankgiro/luhn.ts:luhnValidate")
