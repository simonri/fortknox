"""An SIE import that adds to a year already imported (issue #108). Stubs of src/lib/import/sie-append.ts
(import_export.api.20) for the job's submission and preparation (PLAN 4.10)."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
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
  """What the submission reads of planSIEAppend's plan; its counts, vouchers, series and warnings come with the port."""

  fiscal_period_id: str | None
  base_import_id: str | None
  refusal: SIEAppendRefusal | None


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
