# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""src/lib/invoices/deduction-personnummer.ts (ported early by invoicing.api.01): the display form of an invoice's
ROT/RUT personnummer, `YYYYMMDD-XXXX`, birth date visible and the last four digits hidden.

Invoices store the personnummer only as AES-256-GCM ciphertext (`deduction_personnummer_encrypted`) plus
`deduction_personnummer_last4`. The mask is computed on read, server-side, and never stored: a stored mask next to
the stored last4 would hand any reader the full number by concatenation.
"""

from collections.abc import Mapping
from typing import Any

import structlog

from api.common.port_stub import PortStub
from api.salary import service as salary_service

log = structlog.get_logger("invoices/deduction-personnummer")


def masked_deduction_personnummer(invoice: Mapping[str, Any] | None) -> str | None:
  """Never raises. Nothing stored returns None, and so does a ciphertext that cannot be decrypted (wrong key on a
  restored or self-hosted database, corrupted row): the invoice must still render. Logs the failure without the
  value."""
  encrypted = invoice.get("deduction_personnummer_encrypted") if invoice is not None else None
  if not encrypted:
    return None
  try:
    return salary_service.mask_personnummer(salary_service.decrypt_personnummer(encrypted))
  except PortStub:
    # A stub is not an undecryptable row: it propagates, so the route fails loudly until salary lands (ruling 14).
    raise
  except Exception as err:
    log.error("deduction personnummer decrypt failed; rendering without it", reason=str(err))
    return None
