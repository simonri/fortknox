"""The preview a staged proposal is stored with (port of src/lib/pending-operations/staged-advisories.ts): the staging tool's own note and
the filed-momsperiod note in compliance_warning, as every surface reads them, and the periods the note names beside it
(filed_vat_periods), which a company rule reads before it books a proposal without a person. One call for every door that stages."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class StagedAdvisories:
  preview: dict[str, Any]
  compliance_note: str


async def staged_advisories(
  session: AsyncSession, company_id: UUID | str, op: Mapping[str, Any], compliance_note: str | None, *, user_id: UUID | str, log: Any
) -> StagedAdvisories:
  """stagedAdvisories for `op` ({operation_type, params, preview_data})."""
  from api.agent import service

  filed_vat = await service.staged_filed_vat_note(session, company_id, op, user_id=user_id, log=log)
  note = " ".join(text for text in (compliance_note, filed_vat["text"] if filed_vat else None) if text)
  preview = {
    **op["preview_data"],
    **({"compliance_warning": note} if note else {}),
    **({"filed_vat_periods": filed_vat["periods"]} if filed_vat else {}),
  }
  return StagedAdvisories(preview, note)
