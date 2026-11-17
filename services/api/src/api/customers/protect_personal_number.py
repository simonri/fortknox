"""Encrypt, mask and reveal customers.personal_number (port of src/lib/customers/protect-personal-number.ts).

The column holds AES-256-GCM ciphertext (salary's personnummer helpers); every customer read surface (list, detail,
export) maps rows through mask_customer_row, and the reveal route is the one deliberate drill-in.
"""

from typing import Any

import structlog

from api.common.js_regex import js_re
from api.common.port_stub import PortStub
from api.customers.mask_personal_number import UNDECRYPTABLE_PERSONAL_NUMBER_MASK, mask_customer_personal_number
from api.salary import service as salary

__all__ = [
  "UNDECRYPTABLE_PERSONAL_NUMBER_MASK",
  "encrypt_customer_personal_number",
  "mask_customer_row",
  "mask_embedded_customer",
  "mask_stored_customer_personal_number",
  "reveal_stored_customer_personal_number",
]

log = structlog.get_logger("customers/protect-personal-number")

_LEGACY_PLAINTEXT = js_re(r"^(\d{6}|\d{8})[-+]?\d{4}$")


def encrypt_customer_personal_number(value: str | None) -> str | None:
  return salary.encrypt_personnummer(value) if value else None


def mask_stored_customer_personal_number(value: str | None) -> str | None:
  """Decrypt-and-mask a stored customers.personal_number for display. Never raises: one row with an undecryptable
  value must not 500 a whole endpoint; it logs at error level (never the value) and answers the placeholder mask."""
  if not value:
    return None
  if _LEGACY_PLAINTEXT.search(value):
    return mask_customer_personal_number(value)
  try:
    return mask_customer_personal_number(salary.decrypt_personnummer(value))
  except PortStub:
    # An unported owner is not an undecryptable row (PLAN 4.10): it must surface, not read as '********-????'.
    raise
  except Exception as err:
    log.error("customer personal_number decrypt failed; returning placeholder mask", reason=str(err))  # noqa: TRY400 (the value is never logged, nor its traceback)
    return UNDECRYPTABLE_PERSONAL_NUMBER_MASK


def reveal_stored_customer_personal_number(value: str | None) -> str | None:
  """The stored value back to plaintext: the ONLY function that returns the full identifier. None when nothing is
  stored; raises when the value cannot be decrypted, so the caller can answer with a specific error."""
  if not value:
    return None
  # A legacy plaintext row (written before the 2026-07-15 encryption change, or on a self-hosted DB) is the answer.
  if _LEGACY_PLAINTEXT.search(value):
    return value
  return salary.decrypt_personnummer(value)


def mask_customer_row(row: dict[str, Any]) -> dict[str, Any]:
  return {**row, "personal_number": mask_stored_customer_personal_number(row.get("personal_number"))}


def mask_embedded_customer(row: Any) -> Any:
  """Mask the personnummer on a row that EMBEDS a customer (the `customer:customers(*)` join of the invoice routes).
  Null-safe on both the row and the embed."""
  if not row or not isinstance(row, dict):
    return row
  embedded = row.get("customer")
  if not embedded or not isinstance(embedded, dict):
    return row
  return {**row, "customer": mask_customer_row(embedded)}
