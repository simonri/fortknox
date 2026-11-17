"""Posted verifikat that lack underlag, scoped by the journal list's filters (port of
src/lib/bookkeeping/missing-underlag.ts, ported early by bookkeeping.api.02 for the journal list's missing_underlag
filter and the bulk "Inget underlag krävs" route, so the two can never disagree).

The predicate mirrors the verifikat_without_documents RPC: posted + document-requiring source type, no
current-version document, no BFL 5 kap 7 § hänvisning (a supplier invoice whose retained document is anchored to a
journal entry, or a customer invoice that points at the entry), no journal_entry_no_doc_required exemption.

Accounted chunked the id lookups (150 per PostgREST .in(), for URL length); here each lookup carries the whole
candidate list as one array parameter, which has no URL to outgrow.
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import literal_column, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.service import NEEDS_DOC_SOURCE_TYPES
from api.bookkeeping.journal_entry_references import get_invoice_references_for_journal_entries
from api.bookkeeping.rows import pg_value
from api.bookkeeping.voucher_series_resolver import parse_voucher
from api.common.error_messages import get_error_message
from api.common.journal_total import journal_entry_total_amount
from api.common.zod import js_trim
from api.invoices import service as invoicing


def total_amount_sql(alias: str) -> str:
  """The total_amount computed column (api.common.journal_total) as SQL text over `<alias>.id`."""
  expr = journal_entry_total_amount(literal_column(f"{alias}.id"))
  return str(expr.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


_TOTAL = total_amount_sql("je")


@dataclass(frozen=True, slots=True)
class MissingUnderlagFilters:
  period_id: str | None = None
  series: str | None = None
  date_from: str | None = None
  date_to: str | None = None
  search: str | None = None


class MissingUnderlagQueryError(Exception):
  """A sub-query failed. `user_message` is already mapped through get_error_message (user-facing Swedish), never a
  raw driver message; `cause` is the driver error for the server log."""

  def __init__(self, user_message: str, cause: BaseException | None) -> None:
    super().__init__(user_message)
    self.user_message = user_message
    self.cause = cause


async def _candidates(
  session: AsyncSession, company_id: str, f: MissingUnderlagFilters, extra: str, params: dict[str, Any], *, id_only: bool
) -> list[dict[str, Any]]:
  columns = "je.id" if id_only else f"je.id, je.entry_date, je.voucher_series, je.voucher_number, je.description, {_TOTAL} AS total_amount"
  where = ["je.company_id = :c", "je.status = 'posted'", "je.source_type = ANY(:needs_doc)"]
  if f.period_id:
    where.append("je.fiscal_period_id = CAST(:period AS uuid)")
  if f.series:
    where.append("je.voucher_series = :series")
  if f.date_from:
    where.append("je.entry_date >= CAST(CAST(:date_from AS text) AS date)")
  if f.date_to:
    where.append("je.entry_date <= CAST(CAST(:date_to AS text) AS date)")
  if extra:
    where.append(extra)
  rows = await session.execute(
    text(f"SELECT {columns} FROM journal_entries je WHERE {' AND '.join(where)} ORDER BY je.id"),
    {
      "c": company_id,
      "needs_doc": list(NEEDS_DOC_SOURCE_TYPES),
      "period": f.period_id,
      "series": f.series,
      "date_from": f.date_from,
      "date_to": f.date_to,
      **params,
    },
  )
  return [{k: pg_value(v) for k, v in dict(r).items()} for r in rows.mappings()]


async def resolve_missing_underlag_entries(
  session: AsyncSession, company_id: UUID | str, filters: MissingUnderlagFilters | None = None, *, id_only: bool = False
) -> list[dict[str, Any]]:
  """Every posted, document-requiring entry matching the filters that has neither an underlag nor an exemption, in id
  order (callers sort and page). Each is `{id}` with `id_only`, else also entry_date, voucher_series, voucher_number,
  description and total_amount (the sum of debit lines). Raises MissingUnderlagQueryError when a lookup fails."""
  f = filters or MissingUnderlagFilters()
  search = js_trim(f.search) if f.search else ""
  c = str(company_id)
  try:
    async with session.begin_nested():
      if search:
        # The journal list's search semantics: a voucher-label needle ("A209") also matches series+number.
        needle = f"%{invoicing.escape_like_pattern(search)}%"
        voucher = parse_voucher(search)
        by_description = await _candidates(session, c, f, "je.description ILIKE :needle", {"needle": needle}, id_only=id_only)
        if voucher:
          by_label = await _candidates(
            session, c, f, "je.voucher_series = :vs AND je.voucher_number = :vn", {"vs": voucher[0], "vn": voucher[1]}, id_only=id_only
          )
          merged: dict[str, dict[str, Any]] = {}
          for e in (*by_description, *by_label):
            merged.setdefault(e["id"], e)
          candidates = sorted(merged.values(), key=lambda e: e["id"])
        else:
          candidates = by_description
      else:
        candidates = await _candidates(session, c, f, "", {}, id_only=id_only)
  except DBAPIError as e:
    raise MissingUnderlagQueryError(get_error_message(e), e) from e

  if not candidates:
    return []

  ids = [e["id"] for e in candidates]
  params = {"c": c, "ids": ids}
  try:
    async with session.begin_nested():
      with_doc = {
        str(r[0])
        for r in await session.execute(
          text("""
            SELECT journal_entry_id FROM document_attachments
             WHERE company_id = :c AND is_current_version = true AND journal_entry_id = ANY(CAST(:ids AS uuid[]))
          """),
          params,
        )
      }
      # BFL 5 kap 7 § hänvisning: an entry referenced by a supplier invoice whose source document is retained AND
      # anchored to a journal entry (only anchored docs sit behind the WORM deletion guards).
      for column in ("registration_journal_entry_id", "payment_journal_entry_id"):
        with_doc |= {
          str(r[0])
          for r in await session.execute(
            text(f"""
              SELECT si.{column} FROM supplier_invoices si JOIN document_attachments da ON da.id = si.document_id
               WHERE si.company_id = :c AND si.document_id IS NOT NULL AND da.journal_entry_id IS NOT NULL
                 AND si.{column} = ANY(CAST(:ids AS uuid[]))
            """),
            params,
          )
        }
      with_doc |= {
        str(r[0])
        for r in await session.execute(
          text("""
            SELECT p.journal_entry_id FROM supplier_invoice_payments p
              JOIN supplier_invoices si ON si.id = p.supplier_invoice_id
              JOIN document_attachments da ON da.id = si.document_id
             WHERE p.company_id = :c AND p.journal_entry_id = ANY(CAST(:ids AS uuid[])) AND da.journal_entry_id IS NOT NULL
          """),
          params,
        )
      }
      exempt = {
        str(r[0])
        for r in await session.execute(
          text("SELECT journal_entry_id FROM journal_entry_no_doc_required WHERE company_id = :c AND journal_entry_id = ANY(CAST(:ids AS uuid[]))"),
          params,
        )
      }
  except DBAPIError as e:
    raise MissingUnderlagQueryError(get_error_message(e), e) from e
  # The customer side (#2298): an entry a register invoice points at is backed by that invoice.
  try:
    async with session.begin_nested():
      with_doc |= set(await get_invoice_references_for_journal_entries(session, c, ids))
  except DBAPIError as e:
    raise MissingUnderlagQueryError(get_error_message(e), e) from e

  return [e for e in candidates if e["id"] not in with_doc and e["id"] not in exempt]
