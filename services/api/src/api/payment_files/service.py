"""Payment file services: the Luhn checks other modules call (api.payment_files.luhn, ported by purchasing.api.03)."""

from api.common.port_stub import PortStub
from api.payment_files.account_number import validate_swedish_account_checksum as validate_swedish_account_checksum
from api.payment_files.luhn import format_bankgiro_number as format_bankgiro_number
from api.payment_files.luhn import format_plusgiro_number as format_plusgiro_number
from api.payment_files.luhn import generate_ocr_reference as generate_ocr_reference
from api.payment_files.luhn import luhn_check_digit as luhn_check_digit
from api.payment_files.luhn import luhn_validate as luhn_validate
from api.payment_files.luhn import validate_bankgiro_number as validate_bankgiro_number
from api.payment_files.luhn import validate_ocr_reference as validate_ocr_reference
from api.payment_files.luhn import validate_plusgiro_number as validate_plusgiro_number


def generate_length_digit_ocr_reference(invoice_number: str) -> str | None:
  """generateLengthDigitOcrReference: the OCR reference with Bankgirot's length digit before the check digit, or None when
  the number has no digits or more than 23. Stub (PLAN 4.10) for invoicing's invoice_ocr_reference; reached only with
  company_settings.invoice_ocr_length_digit on. purchasing's delta of lib/bankgiro/luhn.ts brings it."""
  raise PortStub("src/lib/bankgiro/luhn.ts:generateLengthDigitOcrReference")
