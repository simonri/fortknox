"""A company's säte (registered office) from the register (port of src/lib/company/registered-office.ts).

SCB's Säteskommun, the municipality the company is registered in, is the only source
`company_settings.registered_office` is filled from without a person typing it: at company creation, and by
fill_registered_office_from_registry for a company that has none. The postal town of the registered address is `city`
and never säte.
"""

import asyncio
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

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


@dataclass(frozen=True, slots=True)
class RegisteredOfficeFill:
  """What asking the register for a company's missing säte came to.

  present: the company already has one (nothing asked, nothing written); filled: the register had one and it is
  stored now; not_found: no settings row, or the register gave none; not_saved: the register had one but no row
  changed (a säte arrived meanwhile, or the row is closed to this writer)."""

  status: Literal["present", "filled", "not_found", "not_saved"]
  registered_office: str | None = None


async def fill_registered_office_from_registry(session: AsyncSession, company_id: UUID | str, *, deadline_ms: int | None = None) -> RegisteredOfficeFill:
  """Fills an empty company_settings.registered_office from the register. A company created before company creation
  asked the register has none, and its annual report cannot be finalised without it.

  A stored säte is never replaced: the write is guarded on the empty value that was read, so one typed in meanwhile
  stays, and a write that changed no row answers not_saved. The caller decides who may ask (an owner's or admin's
  table; the route requires that role). Raises when the settings cannot be read or written."""
  try:
    async with session.begin_nested():
      settings = (
        await session.execute(text("SELECT registered_office, org_number FROM company_settings WHERE company_id = CAST(:c AS uuid)"), {"c": str(company_id)})
      ).one_or_none()
  except SQLAlchemyError as error:
    raise RuntimeError(f"Failed to read the company's registered office: {error}") from error
  if settings is None:
    return RegisteredOfficeFill("not_found")

  stored = settings.registered_office
  present = js_trim(stored) if isinstance(stored, str) else ""
  if present:
    return RegisteredOfficeFill("present", present)

  registered_office = await registered_office_from_registry(settings.org_number, deadline_ms=deadline_ms)
  if not registered_office:
    return RegisteredOfficeFill("not_found")

  # Blank is NULL or an empty or whitespace-only string: guard on the one that was read.
  guard = "registered_office = :stored" if isinstance(stored, str) else "registered_office IS NULL"
  params: dict[str, Any] = {"ro": registered_office, "c": str(company_id)}
  if isinstance(stored, str):
    params["stored"] = stored
  try:
    async with session.begin_nested():
      changed = (
        await session.execute(
          text(f"UPDATE company_settings SET registered_office = :ro WHERE company_id = CAST(:c AS uuid) AND {guard} RETURNING registered_office"),
          params,
        )
      ).all()
  except SQLAlchemyError as error:
    raise RuntimeError(f"Failed to store the registered office: {error}") from error
  if not changed:
    return RegisteredOfficeFill("not_saved")
  return RegisteredOfficeFill("filled", registered_office)
