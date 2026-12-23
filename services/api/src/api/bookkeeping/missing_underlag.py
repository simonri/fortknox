"""Posted verifikat that lack underlag, scoped by the journal list's filters (port of
src/lib/bookkeeping/missing-underlag.ts at f55bc8614, ported early by bookkeeping.delta.04 for the journal list's
missing_underlag filter and the bulk "Inget underlag krävs" route, so the two can never disagree).

Resolved by list_verifikat_missing_underlag (api.bookkeeping.verifikat_list_rpc) in ONE statement: the
verifikat_without_documents predicate (posted + document-requiring source type, no current-version document, no BFL 5
kap 7 § hänvisning via a supplier invoice whose retained document is anchored or via an issued customer invoice that
points at the entry, no journal_entry_no_doc_required exemption), narrowed by the list's filters, sorted and paged in
SQL (crm#1390).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.like_pattern import escape_like_pattern
from api.bookkeeping.verifikat_list_rpc import list_verifikat_missing_underlag
from api.bookkeeping.voucher_series_resolver import parse_voucher
from api.common.error_messages import get_error_message
from api.common.zod import js_trim


@dataclass(frozen=True, slots=True)
class MissingUnderlagFilters:
  period_id: str | None = None
  # Single uppercase verifikationsserie (A-Z); None = all.
  series: str | None = None
  date_from: str | None = None
  date_to: str | None = None
  # Free-text ilike over the voucher description; a voucher label also matches series + number.
  search: str | None = None


MissingUnderlagOrderColumn = Literal["entry_date", "voucher_series", "voucher_number", "description", "display_amount", "id"]


@dataclass(frozen=True, slots=True)
class MissingUnderlagOrderTerm:
  column: MissingUnderlagOrderColumn
  ascending: bool


# The journal list's sort keys, as the list route parses `sort_by`: (column, ascending), column one of date, voucher,
# total, description.
JournalListSortKey = tuple[str, bool]


def missing_underlag_order(sort_keys: Sequence[JournalListSortKey], legacy_sort_date: str | None) -> list[MissingUnderlagOrderTerm]:
  """missingUnderlagOrder: the complete order of the missing set for the list's sort, with the same key semantics as
  the list's direct query: the sort stack in priority order, a series+number tiebreak in the last key's direction
  unless voucher is already a key, and a final id tiebreak so pages never overlap. Amount keys order by
  display_amount (crm#1280). No keys: the legacy `sort_date`, else series+number ascending."""
  keys: list[JournalListSortKey] = list(sort_keys) if sort_keys else [("date", legacy_sort_date == "asc")] if legacy_sort_date in ("asc", "desc") else []
  terms: list[MissingUnderlagOrderTerm] = []
  for column, ascending in keys:
    match column:
      case "date":
        terms.append(MissingUnderlagOrderTerm("entry_date", ascending))
      case "voucher":
        terms += [MissingUnderlagOrderTerm("voucher_series", ascending), MissingUnderlagOrderTerm("voucher_number", ascending)]
      case "total":
        terms.append(MissingUnderlagOrderTerm("display_amount", ascending))
      case "description":
        terms.append(MissingUnderlagOrderTerm("description", ascending))
  last_ascending = keys[-1][1] if keys else True
  if not any(column == "voucher" for column, _ in keys):
    terms += [MissingUnderlagOrderTerm("voucher_series", last_ascending), MissingUnderlagOrderTerm("voucher_number", last_ascending)]
  terms.append(MissingUnderlagOrderTerm("id", last_ascending))
  return terms


def order_tokens(order: Sequence[MissingUnderlagOrderTerm]) -> list[str]:
  """The RPCs' p_order tokens: `${column}.${asc|desc}`."""
  return [f"{t.column}.{'asc' if t.ascending else 'desc'}" for t in order]


class MissingUnderlagQueryError(Exception):
  """Query failure. `user_message` is already mapped through get_error_message (user-facing Swedish), never a raw
  driver message; `cause` is the driver error (or the RPC's refusal code) for the server log (#2395)."""

  def __init__(self, user_message: str, cause: object) -> None:
    super().__init__(user_message)
    self.user_message = user_message
    self.cause = cause


# Most ids one call returns: the RPC clamps p_limit to the same ceiling.
MISSING_UNDERLAG_PAGE_MAX = 1000


@dataclass(frozen=True, slots=True)
class MissingUnderlagPage:
  # The full filtered total, over every page.
  total: int
  # One page of verifikat ids, in the requested order.
  ids: list[str]


async def list_missing_underlag_page(
  session: AsyncSession,
  company_id: UUID | str,
  filters: MissingUnderlagFilters,
  *,
  limit: int,
  order: Sequence[MissingUnderlagOrderTerm] = (),
  offset: int = 0,
) -> MissingUnderlagPage:
  """listMissingUnderlagPage: one page of the missing set plus its full total, in one RPC call. Raises
  MissingUnderlagQueryError when the RPC fails or refuses."""
  search = (js_trim(filters.search) if filters.search else "") or None
  # This path reads the needle itself, as text and as a voucher label; the list's direct query reads more
  # (verifikat_search), which the RPC takes none of.
  voucher = parse_voucher(search) if search else None
  try:
    async with session.begin_nested():
      result = await list_verifikat_missing_underlag(
        session,
        company_id,
        period_id=filters.period_id,
        series=filters.series,
        date_from=filters.date_from,
        date_to=filters.date_to,
        search_pattern=f"%{escape_like_pattern(search)}%" if search else None,
        search_voucher_series=voucher[0] if voucher else None,
        search_voucher_number=voucher[1] if voucher else None,
        order=order_tokens(order),
        limit=limit,
        offset=offset,
      )
  except DBAPIError as e:
    raise MissingUnderlagQueryError(str(get_error_message(e)), e) from e
  if not result.get("ok"):
    code = result.get("code") or "LIST_VERIFIKAT_MISSING_UNDERLAG_NO_RESULT"
    raise MissingUnderlagQueryError(str(get_error_message(Exception(code))), code)
  return MissingUnderlagPage(total=int(result.get("total_count") or 0), ids=list(result.get("ids") or []))


async def list_all_missing_underlag_ids(session: AsyncSession, company_id: UUID | str, filters: MissingUnderlagFilters) -> list[str]:
  """listAllMissingUnderlagIds: every id in the missing set, for the bulk action that marks them all. Pages through
  the RPC in id order at its ceiling, so the call count follows the size of the answer. Raises
  MissingUnderlagQueryError when a page fails."""
  order = [MissingUnderlagOrderTerm("id", True)]
  ids: list[str] = []
  while True:
    page = await list_missing_underlag_page(session, company_id, filters, order=order, limit=MISSING_UNDERLAG_PAGE_MAX, offset=len(ids))
    ids += page.ids
    if len(page.ids) < MISSING_UNDERLAG_PAGE_MAX or len(ids) >= page.total:
      return ids
