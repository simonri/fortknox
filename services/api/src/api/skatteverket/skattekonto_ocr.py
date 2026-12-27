"""OCR-nummer for Skatteverket Skattekonto payments. Port of src/lib/skatteverket/skattekonto-ocr.ts.

Companies pay tax (skatt + arbetsgivaravgifter + F-skatt + slutlig skatt etc.) to Bankgiro 5050-1055 with an OCR reference. The
reference identifies which Skattekonto receives the credit; Skatteverket applies it to the most recent declared liability.

Format (per Skatteverket "Referensnummer (OCR) för inbetalning till skattekonto"):
  - The person-, samordnings- or organisationsnummer in its TWELVE-digit form: an organisationsnummer carries the "16" prefix
    (5544668808 -> 165544668808), a personnummer its century (880225-1234 -> 198802251234)
  - Followed by a single Luhn check digit
  - Total: 13 digits

Example: 554466-8808 -> "165544668808" + check digit "7" = "1655446688087"

The twelve-digit form is the same "redovisare" identity the AGI and moms APIs take, so it is built with the shared to_redovisare12
converter rather than a second local rule: the payment reference and the declaration it pays must never disagree about who the taxpayer
is.

Reference: https://www.skatteverket.se/privat/etjansterochblanketter/allaetjanster/tjanster/ocrberakning
"""

import math
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.org_number import to_redovisare12
from api.common.js_json import js_to_number
from api.common.js_regex import js_re
from api.companies.entity_type import EntityType
from api.models.integrations_core import ExtensionData
from api.money import from_double, to_double
from api.payment_files.luhn import luhn_check_digit, luhn_validate

SKATTEKONTO_BANKGIRO = "5050-1055"
"""Bankgiro number for all payments to Skattekontot."""

_SKATTEVERKET_EXTENSION_ID = "skatteverket"
_BALANCE_SNAPSHOT_KEY = "skattekonto_balance_snapshot"
_NON_DIGIT = js_re(r"\D")


def generate_skattekonto_ocr(org_or_personnummer: str, entity_type: EntityType) -> str:
  """The Skattekontot OCR reference of a company. Accepts the org_number/personnummer in any common Swedish format ("556012-3456",
  "5560123456", "19880225-1234", "198802251234"); a stored century is kept. Raises FilingIdentityError when the number does not fit the
  legal form: 16 in front of a birth date is a valid reference for nobody."""
  redovisare = to_redovisare12(org_or_personnummer, entity_type)
  return f"{redovisare}{int(luhn_check_digit(redovisare))}"


async def resolve_skattekonto_ocr(session: AsyncSession, company_id: UUID | str, org_or_personnummer: str, entity_type: EntityType) -> str:
  """The OCR to print on a payment file, preferring the one Skatteverket itself reported over the one we derive.

  `saldo.ocrNummer` comes straight out of the skattekonto API and is the authoritative reference for the account we actually sync, which
  the derived value can only approximate: it also covers identities our converter has no rule for (samordningsnummer, GD-nummer) and
  companies whose stored org_number has drifted from the skattekonto they are connected to.

  Falls back to generate_skattekonto_ocr when no snapshot exists (the Skatteverket integration is off or never synced) or the cached value
  fails a Luhn check."""
  reported = await _read_reported_ocr(session, company_id)
  return reported if reported is not None else generate_skattekonto_ocr(org_or_personnummer, entity_type)


async def _read_snapshot(session: AsyncSession, company_id: UUID | str) -> dict[str, Any]:
  """The sync's snapshot of Skatteverket's saldo response; empty without one, or when it cannot be read."""
  try:
    async with session.begin_nested():
      value = (
        await session.execute(
          select(ExtensionData.value).where(
            ExtensionData.company_id == company_id, ExtensionData.extension_id == _SKATTEVERKET_EXTENSION_ID, ExtensionData.key == _BALANCE_SNAPSHOT_KEY
          )
        )
      ).scalar_one_or_none()
  except SQLAlchemyError:
    return {}
  return value if isinstance(value, dict) else {}


def _saldo_field(snapshot: dict[str, Any], key: str) -> Any:
  saldo = snapshot.get("saldo")
  return saldo.get(key) if isinstance(saldo, dict) else None


async def _read_reported_ocr(session: AsyncSession, company_id: UUID | str) -> str | None:
  raw = _saldo_field(await _read_snapshot(session, company_id), "ocrNummer")
  if not isinstance(raw, str):
    return None
  # Bankgirot accepts 2-25 digit OCR references; anything else in the cache is not something we can put on a payment file, so fall back to
  # the computed value rather than shipping it.
  digits = _NON_DIGIT.sub("", raw)
  if len(digits) < 2 or len(digits) > 25:
    return None
  return digits if luhn_validate(digits) else None


def _saldo_number(raw: Any) -> Decimal | None:
  if raw is None or isinstance(raw, dict | list):
    return None
  saldo = js_to_number(raw) if isinstance(raw, str) else to_double(int(raw) if isinstance(raw, bool) else raw)
  return from_double(saldo) if math.isfinite(saldo) else None


async def read_reported_skattekonto_saldo(session: AsyncSession, company_id: UUID | str) -> dict[str, Any] | None:
  """The saldo Skatteverket last reported for the skattekonto (positive = money on the account), from the same snapshot, with when it was
  fetched (ISO text, or None): `{saldo, fetched_at}`; None without a snapshot or a readable saldo. Information for a person deciding what to
  pay in: nothing is netted against it."""
  snapshot = await _read_snapshot(session, company_id)
  saldo = _saldo_number(_saldo_field(snapshot, "saldoSkatteverket"))
  if saldo is None:
    return None
  fetched = snapshot.get("fetchedAt")
  if not isinstance(fetched, int | float) or isinstance(fetched, bool):
    return {"saldo": saldo, "fetched_at": None}
  at = datetime.fromtimestamp(fetched / 1000, UTC)
  return {"saldo": saldo, "fetched_at": f"{at.strftime('%Y-%m-%dT%H:%M:%S')}.{at.microsecond // 1000:03d}Z"}
