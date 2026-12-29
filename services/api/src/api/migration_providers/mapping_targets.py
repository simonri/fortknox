"""The accounts a source account may be mapped onto (port of
src/extensions/general/arcim-migration/lib/mapping-targets.ts, ported early by import_export.api.02).

The company's own chart first, then the BAS catalogue for standard accounts it has not created yet. BAS alone hides
every account a company added outside the standard (BAS defines 3000-3004 and stops, so an active 3005 could not be
selected); the chart alone can be nearly empty on a first migration. On a collision the company row wins: its name is
the label the user is looking for. A failed read degrades to BAS: an incomplete list still lets the migration proceed.
"""

from typing import Any, NotRequired, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_data import BAS_REFERENCE
from api.accounts.ops import attempt, db_message


class MappingTarget(TypedDict):
  account_number: str
  account_name: str
  account_class: NotRequired[int]
  """Grouping in the dropdown."""


def _target(number: str, name: str, account_class: int | None = None) -> MappingTarget:
  """BAS numbers are 4 digits and the first is the class: 3005 is class 3."""
  target: MappingTarget = {"account_number": number, "account_name": name}
  if account_class is None and number[:1].isascii() and number[:1].isdigit():
    account_class = int(number[0])
  if account_class is not None:
    target["account_class"] = account_class
  return target


async def build_mapping_targets(session: AsyncSession, company_id: str, log: Any = None) -> list[MappingTarget]:
  found = await attempt(
    session, "SELECT account_number, account_name, account_class FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid)", {"c": company_id}
  )
  if found.error is not None and log is not None:
    # Leave a trace, so a mapping made against an incomplete list can be explained afterwards.
    log.warn("chart_of_accounts read failed; mapping targets fall back to BAS only", {"companyId": company_id, "reason": db_message(found.error)})
  own = {row["account_number"]: _target(row["account_number"], row["account_name"] or "", row["account_class"]) for row in found.rows}
  bas = (_target(b["account_number"], b["account_name"]) for b in BAS_REFERENCE if b["account_number"] not in own)
  return sorted([*own.values(), *bas], key=lambda target: target["account_number"])
