"""Payment file services. Stubs for the parts other modules need before purchasing is ported (PLAN 4.10)."""

from api.common.port_stub import PortStub


def luhn_validate(number: str) -> bool:
  """True when the last digit of `number` is the Luhn (mod-10) check digit of the rest."""
  raise PortStub("src/lib/bankgiro/luhn.ts:luhnValidate")


def validate_bankgiro_number(value: str) -> bool:
  """7 or 8 digits (hyphens and whitespace stripped) with a valid Luhn check digit."""
  raise PortStub("src/lib/bankgiro/luhn.ts:validateBankgiroNumber")
