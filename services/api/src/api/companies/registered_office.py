"""A company's säte (registered office) from the register (port of src/lib/company/registered-office.ts).

SCB's Säteskommun, the municipality the company is registered in, is the only source company creation fills
`company_settings.registered_office` from. The postal town of the registered address is `city` and never säte.
"""

import asyncio
from typing import Any

from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.common.zod import js_trim
from api.parties import service as parties_service

log = create_logger("company.registered-office")

# SCB answers a lookup in well under a second; company creation never waits longer than this for it.
REGISTERED_OFFICE_LOOKUP_DEADLINE_MS = 5_000


def registered_office_from_scb_facts(facts: list[Any]) -> str | None:
  """The säte municipality in SCB's facts, or None when SCB gave none."""
  seat = next((fact for fact in facts if fact.field == "seat"), None)
  value = seat.value if seat is not None else None
  municipality = value.get("municipality") if isinstance(value, dict) else None
  trimmed = js_trim(municipality) if isinstance(municipality, str) else ""
  return trimmed or None


async def _lookup(org_number: str, deadline_ms: int) -> str | None:
  result = await parties_service.scb_lookup_by_org_number(org_number, timeout_ms=deadline_ms)
  return registered_office_from_scb_facts(result.facts) if result.found else None


async def registered_office_from_registry(org_number: str | None, *, deadline_ms: int | None = None) -> str | None:
  """Best effort: None when SCB is not configured, the number is a personnummer (an enskild firma has no säte), SCB
  has no row or no seat for it, or the call failed or ran past the deadline. A company is created without a säte
  rather than delayed or refused."""
  if not org_number or not parties_service.is_legal_person_org_number(org_number) or not parties_service.is_scb_configured():
    return None
  deadline = REGISTERED_OFFICE_LOOKUP_DEADLINE_MS if deadline_ms is None else deadline_ms
  try:
    return await asyncio.wait_for(_lookup(org_number, deadline), timeout=deadline / 1000)
  except TimeoutError:
    return None
  except PortStub:
    raise
  except Exception as e:
    log.warn("scb lookup failed", {"message": str(e)})
    return None
