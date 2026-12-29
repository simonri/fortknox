"""An SIE import that adds to a year already imported (issue #108). Stubs of src/lib/import/sie-append.ts
(import_export.api.20) for the job's submission and preparation (PLAN 4.10)."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub

_SOURCE = "src/lib/import/sie-append.ts"


@dataclass(frozen=True, slots=True)
class SIEAppendRefusal:
  code: str
  message: str
  details: dict[str, Any]


@dataclass(frozen=True, slots=True)
class SIEAppendGroupResult:
  entries: list[dict[str, Any]]
  """The entries to book."""
  present: int
  possible_duplicates_skipped: int
  possible_duplicates_included: int
  conflicts: list[dict[str, Any]]
  invalid: list[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class SIEAppendPlan:
  """planSIEAppend's plan. The submission reads the first three; the rest, dicts under their TS keys, is what the preview
  shows (import_export.api.20 fills it)."""

  fiscal_period_id: str | None
  base_import_id: str | None
  refusal: SIEAppendRefusal | None
  fiscal_year: dict[str, str] | None = None
  counts: dict[str, int] = field(default_factory=dict)
  """total, present, conflicts, possibleDuplicates, new, toAdd."""
  vouchers: list[dict[str, Any]] = field(default_factory=list)
  """Every voucher that is not already booked, in file order (at most LIST_LIMIT)."""
  vouchers_truncated: bool = False
  series: list[dict[str, Any]] = field(default_factory=list)
  year_series: list[str] = field(default_factory=list)
  """The series the year already uses: where a new series can be mapped to."""
  warnings: list[str] = field(default_factory=list)

  def to_json(self) -> dict[str, Any]:
    refusal = self.refusal
    return {
      "fiscalPeriodId": self.fiscal_period_id,
      "baseImportId": self.base_import_id,
      "fiscalYear": self.fiscal_year,
      "counts": self.counts,
      "vouchers": self.vouchers,
      "vouchersTruncated": self.vouchers_truncated,
      "series": self.series,
      "yearSeries": self.year_series,
      "warnings": self.warnings,
      "refusal": {"code": refusal.code, "message": refusal.message, "details": refusal.details} if refusal else None,
    }


async def plan_sie_append(
  session: AsyncSession, company_id: UUID | str, parsed: Mapping[str, Any], mappings: Sequence[Mapping[str, Any]], options: Mapping[str, Any]
) -> SIEAppendPlan:
  """planSIEAppend: the verdict, read-only, on adding `parsed`, which carries its fiscal year, to the year it belongs to."""
  raise PortStub(f"{_SOURCE}:planSIEAppend")


async def read_sie_append_verdicts(
  session: AsyncSession, company_id: UUID | str, period_id: UUID | str, source_program: str | None, entries: Sequence[Mapping[str, Any]]
) -> Any:
  """readSIEAppendVerdicts: for each prepared entry, whether the books hold it (present, conflict, possible_duplicate, new)."""
  raise PortStub(f"{_SOURCE}:readSIEAppendVerdicts")


def select_sie_append_entries(
  entries: Sequence[dict[str, Any]],
  verdicts: Any,
  voucher_at: Callable[[int], Mapping[str, Any]],
  account_map: Mapping[str, str],
  options: Mapping[str, Any],
) -> SIEAppendGroupResult:
  """selectSIEAppendEntries: the entries to book, without their number gaps, and what stands in the way. `voucher_at` gives
  the source voucher of an entry's ordinal."""
  raise PortStub(f"{_SOURCE}:selectSIEAppendEntries")


def invalid_skipped_vouchers(skipped: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """invalidSkippedVouchers: the skipped vouchers an append cannot leave out."""
  raise PortStub(f"{_SOURCE}:invalidSkippedVouchers")


def append_conflict_refusal(conflicts: Sequence[Mapping[str, Any]]) -> SIEAppendRefusal:
  raise PortStub(f"{_SOURCE}:appendConflictRefusal")


def append_invalid_refusal(invalid: Sequence[Mapping[str, Any]]) -> SIEAppendRefusal:
  raise PortStub(f"{_SOURCE}:appendInvalidRefusal")


def append_nothing_new_refusal(present: int, skipped_duplicates: int) -> SIEAppendRefusal:
  raise PortStub(f"{_SOURCE}:appendNothingNewRefusal")


@dataclass(frozen=True, slots=True)
class SIEAppendYear:
  fiscal_period_id: str
  name: str
  start: str
  end: str
  base_import_id: str
  source_year: dict[str, str] | None
  """`{start, end}` of the file the base imported (its #RAR), which the source system exports by; None when the import did
  not record it."""


async def appendable_sie_years(session: AsyncSession, company_id: UUID | str, program: str) -> list[SIEAppendYear]:
  """appendableSIEYears: the fiscal years a top-up of files from `program` can add vouchers to, oldest first: each whose
  newest base imported a file of that program, and that is neither closed nor locked."""
  raise PortStub(f"{_SOURCE}:appendableSIEYears")
