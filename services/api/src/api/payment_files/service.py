"""Payment file services. Stubs for the parts other modules need before purchasing is ported (PLAN 4.10)."""

from api.common.port_stub import PortStub


def luhn_validate(number: str) -> bool:
  """True when the last digit of `number` is the Luhn (mod-10) check digit of the rest."""
  raise PortStub("src/lib/bankgiro/luhn.ts:luhnValidate")


def validate_bankgiro_number(value: str) -> bool:
  """7 or 8 digits (hyphens and whitespace stripped) with a valid Luhn check digit."""
  raise PortStub("src/lib/bankgiro/luhn.ts:validateBankgiroNumber")


def validate_plusgiro_number(value: str) -> bool:
  """2-8 digits (hyphens and whitespace stripped) with a valid Luhn check digit. Stub (PLAN 4.10), needed by
  banking.api.06 (lib/payments/supplier-payee.ts)."""
  raise PortStub("src/lib/bankgiro/luhn.ts:validatePlusgiroNumber")


def validate_ocr_reference(ocr: str) -> bool:
  """A Swedish OCR reference: 2-25 ASCII digits with a valid Luhn check digit. Stub (PLAN 4.10), needed by
  banking.api.06 (lib/payments/supplier-payee.ts)."""
  raise PortStub("src/lib/bankgiro/luhn.ts:validateOcrReference")


def generate_ocr_reference(invoice_number: str) -> str:
  """The invoice number's digits plus their Luhn check digit (2-25 digits); the input unchanged when it has no digits
  or more than 24. Stub (PLAN 4.10), needed by invoicing.api.01 (lib/invoices/ocr-keys.ts)."""
  raise PortStub("src/lib/bankgiro/luhn.ts:generateOcrReference")


def format_bankgiro_number(value: str) -> str:
  """7 digits as XXX-XXXX, 8 as XXXX-XXXX (hyphens and whitespace stripped); anything else unchanged. Stub (PLAN
  4.10), needed by invoicing.api.01 (lib/invoices/bank-payment-qr.ts)."""
  raise PortStub("src/lib/bankgiro/luhn.ts:formatBankgiroNumber")


def format_plusgiro_number(value: str) -> str:
  """2-8 digits with a hyphen before the check digit (hyphens and whitespace stripped); anything else unchanged.
  Stub (PLAN 4.10), needed by invoicing.api.01 (lib/invoices/bank-payment-qr.ts)."""
  raise PortStub("src/lib/bankgiro/luhn.ts:formatPlusgiroNumber")
