"""The corrections that stop an SIE import from being undone or replaced, named for the reader (port of
src/lib/import/sie-live-corrections.ts, PH 223).

request_sie_import_undo refuses while a verifikat of the import has a live correction: a rättelse reached through
correction_of_id, at any depth, that is a draft or posted and not itself part of the import. Undoing would leave the
correction without its original, and a replacement would count it twice."""

import math
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.voucher_series_resolver import format_voucher

# Corrections stack at most 3 deep in practice; the bound only stops a cycle.
_MAX_DEPTH = 10
_NAMED = 5
_COLUMNS = "id, voucher_series, voucher_number, correction_of_id, import_batch_id"


@dataclass(frozen=True, slots=True)
class LiveCorrection:
  """`original`: the imported verifikat ("D980"). `correction`: the rättelse ("D1471"). None for one without a number."""

  original: str | None
  correction: str | None


def _label(row: dict[str, Any]) -> str | None:
  return format_voucher(row) if row["voucher_number"] else None


async def find_live_corrections(session: AsyncSession, company_id: UUID | str, import_id: UUID | str) -> list[LiveCorrection]:
  """Every live correction that descends from a verifikat of the import. Corrections are few, so the read starts from
  the company's live ones and walks up correction_of_id. Read only."""
  imported = str(import_id)

  async def read(where: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    rows = await session.execute(text(f"SELECT {_COLUMNS} FROM journal_entries WHERE company_id = :c AND {where} ORDER BY id"), {"c": company_id, **params})
    return [dict(row) for row in rows.mappings()]

  def of_import(row: dict[str, Any]) -> bool:
    return row["import_batch_id"] is not None and str(row["import_batch_id"]) == imported

  live = await read("correction_of_id IS NOT NULL AND status IN ('draft', 'posted')", {})
  candidates = [row for row in live if not of_import(row)]
  if not candidates:
    return []

  known = {row["id"]: row for row in live}
  frontier = {row["correction_of_id"] for row in candidates} - known.keys()
  for _ in range(_MAX_DEPTH):
    if not frontier:
      break
    fetched = await read("id = ANY(:ids)", {"ids": list(frontier)})
    known |= {row["id"]: row for row in fetched}
    frontier = {row["correction_of_id"] for row in fetched if not of_import(row) and row["correction_of_id"]} - known.keys()

  found: list[tuple[float, LiveCorrection]] = []
  for correction in candidates:
    node = known.get(correction["correction_of_id"])
    for _ in range(_MAX_DEPTH):
      if node is None:
        break
      if of_import(node):
        number = correction["voucher_number"]
        found.append((math.inf if number is None else number, LiveCorrection(original=_label(node), correction=_label(correction))))
        break
      node = known.get(node["correction_of_id"]) if node["correction_of_id"] else None
  return [correction for _, correction in sorted(found, key=lambda item: item[0])]


def live_correction_sentence(corrections: list[LiveCorrection], action: Literal["undo", "replace"]) -> str:
  """The Swedish refusal: which imported verifikat were corrected, by which correction, why that stops the action, and
  what to do instead."""
  named = [
    f"{c.original or 'ett verifikat'} med {f'rättelse {c.correction}' if c.correction else 'en rättelse som är ett utkast'}" for c in corrections[:_NAMED]
  ]
  rest = len(corrections) - len(named)
  listed = ", ".join(named) + (f" och {rest} till" if rest > 0 else "")
  if action == "replace":
    head = "Den tidigare importen av räkenskapsåret kan inte ersättas"
    why = "Rättelserna skulle ligga kvar och räknas dubbelt bredvid den nya importen."
    after = "och importera sedan året igen. Vill du behålla rättelserna, behåll den tidigare importen av året."
  else:
    head = "Importen kan inte ångras"
    why = "Rättelserna skulle ligga kvar utan sina original."
    after = "och ångra sedan importen."
  return (
    f"{head}: verifikat från importen har rättats efter importen ({listed}). {why} "
    + f"Återför rättelserna först (öppna verifikationen under Bokföring > Verifikationer och välj Återför (storno)), {after}"
  )
