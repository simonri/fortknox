"""What the förening adds to its förenklat årsbokslut beyond the ledger, one row per räkenskapsår (forenklat_arsbokslut_inputs):
the eligibility confirmation with who and when, the tilläggsupplysningar (BFNAR 2010:1 5.3) and the styrelseledamöter who sign
(src/lib/bokslut/forenklat-arsbokslut/inputs-service.ts).

A database error is raised untouched, so the route keeps its SQLSTATE (a CHECK violation becomes a 400, a refused write a
403)."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_value
from api.closing import repository
from api.closing.own_name import require_own_name
from api.common.zod import js_trim
from api.models.closing import ForenklatArsbokslutInput


class ForenklatArsbokslutSignatory(TypedDict):
  name: str
  # Ordförande, kassör, ledamot: printed under the name; None prints none.
  role: str | None


class ForenklatArsbokslutInputs(TypedDict):
  # When a member confirmed the BFL 6 kap. 3 § conditions for the year; None until then.
  eligibility_confirmed_at: str | None
  # Tilläggsupplysningar, printed after the balansräkning.
  notes: str | None
  signatories: list[ForenklatArsbokslutSignatory]
  updated_at: str | None


def _signatory(entry: Any) -> ForenklatArsbokslutSignatory | None:
  """A stored signatory, None for one without a name."""
  if not isinstance(entry, Mapping):
    return None
  name, role = entry.get("name"), entry.get("role")
  if not isinstance(name, str) or not js_trim(name):
    return None
  return {"name": name, "role": role if isinstance(role, str) and js_trim(role) else None}


def _from_row(row: ForenklatArsbokslutInput | None) -> ForenklatArsbokslutInputs:
  if row is None:
    return {"eligibility_confirmed_at": None, "notes": None, "signatories": [], "updated_at": None}
  return {
    "eligibility_confirmed_at": pg_value(row.eligibility_confirmed_at),
    "notes": row.notes,
    "signatories": [signatory for entry in row.signatories if (signatory := _signatory(entry))],
    "updated_at": pg_value(row.updated_at),
  }


async def get_forenklat_arsbokslut_inputs(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> ForenklatArsbokslutInputs:
  return _from_row(await repository.forenklat_arsbokslut_inputs(session, company_id, fiscal_period_id))


async def save_forenklat_arsbokslut_inputs(
  session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: UUID, update: Mapping[str, Any]
) -> ForenklatArsbokslutInputs:
  """Save the year's row: the fields present in `update` (eligibility_confirmed, notes, signatories) are replaced, the others keep
  their stored value. A confirmation already on record keeps its original who and when; false withdraws it. A missing or blank
  role prints no role."""
  require_own_name(session, user_id, "forenklat_arsbokslut_inputs")
  stored = await repository.forenklat_arsbokslut_inputs(session, company_id, fiscal_period_id)

  if "notes" in update:
    notes = js_trim(update["notes"] or "") or None
  else:
    notes = stored.notes if stored else None

  signatories: list[Any]
  if "signatories" in update:
    trimmed = [(js_trim(s["name"]), js_trim(s.get("role") or "")) for s in update["signatories"]]
    signatories = [{"name": name, "role": role or None} for name, role in trimmed if name]
  else:
    signatories = stored.signatories if stored else []

  confirmed_at = stored.eligibility_confirmed_at if stored else None
  confirmed_by = stored.eligibility_confirmed_by if stored else None
  if not update.get("eligibility_confirmed", confirmed_at is not None):
    confirmed_at = confirmed_by = None
  elif confirmed_at is None:
    confirmed_at, confirmed_by = datetime.now(UTC), user_id

  return _from_row(
    await repository.upsert_forenklat_arsbokslut_inputs(
      session,
      {
        "company_id": company_id,
        "fiscal_period_id": fiscal_period_id,
        "eligibility_confirmed_at": confirmed_at,
        "eligibility_confirmed_by": confirmed_by,
        "notes": notes,
        "signatories": signatories,
        "updated_by": user_id,
      },
    )
  )
