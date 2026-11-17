"""Underlag import (port of src/lib/documents/underlag-import.ts, ported early by documents.api.01): attach a folder of
receipt files to already-migrated verifikat, using nothing but the voucher reference in each filename.

A SIE file carries the ledger but not the underlag. Systems that export both name each receipt after its verifikat
(`A31_<id>.pdf`), and the SIE import preserved that same identity on every entry, so the pairing is a lookup rather
than an interpretation. No AI, no amount matching, no date windows.

This module only PLANS: the plan goes back to the user, who approves it, and each approved row is then attached one
file at a time. Linking a document to a posted verifikat makes it räkenskapsinformation, which can never be
re-pointed (BFL 7 kap).

EVERY plan is scoped to one fiscal year, which the user declares. Source systems restart voucher numbering every year
and a filename carries no year, so `A31` alone does not identify a verifikat. Cardinality is not identity: a file can
only ever land in the year the user named.
"""

from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.documents import voucher_ref_resolver as resolver
from api.documents.filename_voucher_ref import parse_voucher_ref_from_file_name
from api.documents.voucher_ref_resolver import FiscalPeriodRow, VoucherRow

type UnderlagPlanStatus = Literal[
  # Exactly one open verifikat: safe to pre-select.
  "matched",
  # Resolved, but the filename gave no series (or a collision-list ref): a human confirms the pick.
  "needs_confirmation",
  # The ref exists several times: the user picks which one.
  "ambiguous",
  # The only candidate sits in a closed or locked period: the DB will refuse.
  "period_locked",
  # Parsed a ref, but no migrated verifikat carries it.
  "no_match",
  # The filename carries no readable voucher reference.
  "unparsed",
]


class UnderlagPlanCandidate(TypedDict):
  journal_entry_id: str
  # Our own label after renumbering, e.g. `A47`.
  voucher_label: str | None
  # The label the source system used, i.e. what the filename says, e.g. `A31`.
  source_voucher_label: str | None
  entry_date: str
  description: str | None
  period_locked: bool


class ParsedRef(TypedDict):
  series: str | None
  number: int


class UnderlagPlanRow(TypedDict):
  file_name: str
  status: UnderlagPlanStatus
  parsed_ref: ParsedRef | None
  # The single resolved target, when there is exactly one.
  journal_entry_id: str | None
  # Every candidate, so an ambiguous row can be resolved by hand.
  candidates: list[UnderlagPlanCandidate]


@dataclass(slots=True)
class UnderlagPlanSummary:
  total: int = 0
  matched: int = 0
  needs_confirmation: int = 0
  ambiguous: int = 0
  period_locked: int = 0
  no_match: int = 0
  unparsed: int = 0

  def to_dict(self) -> dict[str, int]:
    return {
      "total": self.total,
      "matched": self.matched,
      "needs_confirmation": self.needs_confirmation,
      "ambiguous": self.ambiguous,
      "period_locked": self.period_locked,
      "no_match": self.no_match,
      "unparsed": self.unparsed,
    }


@dataclass(slots=True)
class UnderlagPlan:
  rows: list[UnderlagPlanRow] = field(default_factory=list)
  summary: UnderlagPlanSummary = field(default_factory=UnderlagPlanSummary)
  # The fiscal year every row in this plan was resolved against.
  fiscal_period_id: str = ""
  # True when the SELECTED fiscal year holds no migrated entry carrying a source voucher ref: either it was never
  # imported from SIE, or the import predates the columns. Often it just means the wrong year is selected.
  no_source_refs: bool = False

  def to_dict(self) -> dict[str, Any]:
    return {"rows": self.rows, "summary": self.summary.to_dict(), "fiscal_period_id": self.fiscal_period_id, "no_source_refs": self.no_source_refs}


def is_period_locked(period: dict[str, Any] | FiscalPeriodRow | None) -> bool:
  """enforce_period_lock_documents' condition: a document cannot be linked to a verifikat whose fiscal period is
  closed or locked. The company lock date does not apply to documents. Shared with gnubok_link_documents_to_vouchers
  so both receipt-migration previews predict the same refusal."""
  return bool(period["is_closed"] or period["locked_at"] is not None) if period else False


def _to_candidate(entry: VoucherRow, periods: dict[str, FiscalPeriodRow]) -> UnderlagPlanCandidate:
  return {
    "journal_entry_id": entry["id"],
    "voucher_label": resolver.voucher_label(dict(entry)),
    "source_voucher_label": resolver.source_voucher_label(dict(entry)),
    "entry_date": entry["entry_date"],
    "description": entry.get("description"),
    "period_locked": is_period_locked(periods.get(entry["fiscal_period_id"])),
  }


async def build_underlag_plan(session: AsyncSession, company_id: UUID | str, file_names: list[str], fiscal_period_id: str) -> UnderlagPlan:
  """The match plan for a set of filenames, inside one declared fiscal year. Reads only: no upload, no link. The same
  function backs the preview and the per-file attach check, so the server never links a file to a verifikat the
  preview would not have proposed."""
  parsed = [(name, parse_voucher_ref_from_file_name(name)) for name in file_names]
  numbers = [ref.number for _, ref in parsed if ref is not None]

  vouchers = await resolver.fetch_vouchers_for_numbers(session, company_id, numbers, fiscal_period_id)
  period_rows = await resolver.fetch_fiscal_periods(session, company_id)

  # The single most important line in this module: candidates outside the declared year are dropped BEFORE the index
  # is built, so no downstream branch can ever see, count or propose one.
  index = resolver.build_voucher_index(v for v in vouchers if v["fiscal_period_id"] == fiscal_period_id)
  periods = {p["id"]: p for p in period_rows}

  summary = UnderlagPlanSummary(total=len(parsed))
  rows: list[UnderlagPlanRow] = []
  for file_name, ref in parsed:
    if ref is None:
      summary.unparsed += 1
      rows.append({"file_name": file_name, "status": "unparsed", "parsed_ref": None, "journal_entry_id": None, "candidates": []})
      continue

    parsed_ref: ParsedRef = {"series": ref.series, "number": ref.number}
    entries = (
      resolver.candidates_for_ref(index, {"series": ref.series, "number": ref.number}) if ref.series else resolver.candidates_for_number(index, ref.number)
    )
    candidates = [_to_candidate(entry, periods) for entry in entries]

    if not candidates:
      summary.no_match += 1
      rows.append({"file_name": file_name, "status": "no_match", "parsed_ref": parsed_ref, "journal_entry_id": None, "candidates": []})
      continue

    if len(candidates) > 1:
      # Inside one fiscal year a source ref should be unique: a re-imported year or a series-less filename hitting
      # several series. Hand the choice back rather than pick.
      summary.ambiguous += 1
      rows.append({"file_name": file_name, "status": "ambiguous", "parsed_ref": parsed_ref, "journal_entry_id": None, "candidates": candidates})
      continue

    only = candidates[0]
    status: UnderlagPlanStatus
    if only["period_locked"]:
      summary.period_locked += 1
      status = "period_locked"
    elif not ref.auto_selectable:
      summary.needs_confirmation += 1
      status = "needs_confirmation"
    else:
      summary.matched += 1
      status = "matched"
    rows.append({"file_name": file_name, "status": status, "parsed_ref": parsed_ref, "journal_entry_id": only["journal_entry_id"], "candidates": candidates})

  # Only worth a round-trip when nothing landed: it tells "wrong filenames" from "this year holds no source refs".
  landed = summary.matched + summary.needs_confirmation + summary.ambiguous + summary.period_locked
  no_source_refs = not await resolver.has_source_ref_vouchers(session, company_id, fiscal_period_id) if landed == 0 else False

  return UnderlagPlan(rows=rows, summary=summary, fiscal_period_id=fiscal_period_id, no_source_refs=no_source_refs)


async def plan_permits_attach(
  session: AsyncSession, company_id: UUID | str, file_name: str, journal_entry_id: str, fiscal_period_id: str, override: bool
) -> bool:
  """Whether attaching `file_name` to `journal_entry_id` is permitted by the plan: the file the browser uploads must
  land on a verifikat the preview would propose for that name. `fiscal_period_id` is the declared year, which the
  route has ALREADY asserted equal to the target entry's own period.

  `override` marks a deliberate manual assignment, honored ONLY when the filename is unresolvable in the declared year
  (no parse, or no candidate): a filename the resolver CAN place must land where it points, override or not."""
  plan = await build_underlag_plan(session, company_id, [file_name], fiscal_period_id)
  row = plan.rows[0] if plan.rows else None
  if row is None:
    return False
  if any(candidate["journal_entry_id"] == journal_entry_id for candidate in row["candidates"]):
    return True
  return override and len(row["candidates"]) == 0
