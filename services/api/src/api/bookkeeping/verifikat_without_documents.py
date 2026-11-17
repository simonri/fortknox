"""Port of the `verifikat_without_documents(p_company_id, p_since, p_min_amount, p_limit, p_offset)` RPC (db_objects:
bookkeeping, python_service; mcp_optimization_plan P0-2), ported early by bookkeeping.tests.03. Its caller is the MCP
server's gnubok_list_verifikat_without_documents tool and the vat_close_check completeness count (mcp module).

One page of the company's posted verifikat that still lack underlag, newest first:

- Only source types whose affärshändelse requires an underlag (NEEDS_DOC_SOURCE_TYPES, lib/worklist/types.ts).
- No current-version document, no journal_entry_no_doc_required waiver.
- No BFL 5 kap 7 § hänvisning: a supplier invoice (registration, payment or a supplier_invoice_payments row) whose
  source document is ANCHORED to a verifikat, or an ISSUED customer invoice (or its payment row) that points at it.
- `since` filters entry_date, `min_amount` filters the gross amount (the debit sum rounded to öre) in SQL, so
  `total_count` respects it and consecutive pages are disjoint and complete.

`limit` is clamped to 1..100 (NULL → 20), `offset` and `min_amount` to >= 0. The return is the RPC's jsonb as a dict:
`{ok: True, total_count, verifikat: [...]}`, or `{ok: False, code: 'VERIFIKAT_WITHOUT_DOCUMENTS_FORBIDDEN'}`.

Tenancy: the SQL was SECURITY DEFINER and refused an anon/authenticated caller whose company was NULL or not among
user_company_ids(); the service role read any company. Here a signed-in caller (`app.current_user_id()` set) is that
JWT caller, and the user-less server path is the service role (DECISIONS, platform.tests.02).
"""

from datetime import date
from decimal import Decimal
from typing import Any, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.service import NEEDS_DOC_SOURCE_TYPES

FORBIDDEN_CODE = "VERIFIKAT_WITHOUT_DOCUMENTS_FORBIDDEN"


class VerifikatWithoutDocumentsRow(TypedDict):
  journal_entry_id: str
  voucher_series: str | None
  voucher_number: int
  entry_date: str
  description: str | None
  source_type: str
  gross_amount: Decimal


class VerifikatWithoutDocumentsResult(TypedDict):
  ok: bool
  code: NotRequired[str]
  total_count: NotRequired[int]
  verifikat: NotRequired[list[VerifikatWithoutDocumentsRow]]


_FORBIDDEN = text("""
  SELECT app.current_user_id() IS NOT NULL
         AND (CAST(:company_id AS uuid) IS NULL
              OR NOT EXISTS (SELECT 1 FROM public.user_company_ids() AS c(id) WHERE c.id = CAST(:company_id AS uuid)))
""")

_PAGE = text("""
  WITH candidates AS (
    SELECT
      je.id,
      je.voucher_series,
      je.voucher_number,
      je.entry_date,
      je.description,
      je.source_type,
      round(coalesce(sum(l.debit_amount), 0), 2) AS gross_amount
    FROM public.journal_entries je
    LEFT JOIN public.journal_entry_lines l ON l.journal_entry_id = je.id
    WHERE je.company_id = CAST(:company_id AS uuid)
      AND je.status = 'posted'
      AND je.source_type = ANY(:needs_doc)
      -- Superseded document versions do not satisfy BFL underlag.
      AND NOT EXISTS (
        SELECT 1 FROM public.document_attachments d
        WHERE d.journal_entry_id = je.id AND d.is_current_version = true
      )
      -- Explicitly waived (e.g. internal transfers).
      AND NOT EXISTS (
        SELECT 1 FROM public.journal_entry_no_doc_required x
        WHERE x.journal_entry_id = je.id
      )
      -- BFL 5 kap 7 § hänvisning, supplier side: the invoice's source document must be ANCHORED.
      AND NOT EXISTS (
        SELECT 1
        FROM public.supplier_invoices si
        JOIN public.document_attachments sd ON sd.id = si.document_id
        WHERE si.company_id = CAST(:company_id AS uuid)
          AND sd.journal_entry_id IS NOT NULL
          AND (si.registration_journal_entry_id = je.id
            OR si.payment_journal_entry_id = je.id)
      )
      -- Partial payments link through supplier_invoice_payments.
      AND NOT EXISTS (
        SELECT 1
        FROM public.supplier_invoice_payments sip
        JOIN public.supplier_invoices sip_si ON sip_si.id = sip.supplier_invoice_id
        JOIN public.document_attachments sipd ON sipd.id = sip_si.document_id
        WHERE sip.journal_entry_id = je.id
          AND sip_si.company_id = CAST(:company_id AS uuid)
          AND sipd.journal_entry_id IS NOT NULL
      )
      -- Customer side (#2298): an ISSUED invoice (not draft/cancelled) backs the entry it points at.
      AND NOT EXISTS (
        SELECT 1 FROM public.invoices i
        WHERE i.company_id = CAST(:company_id AS uuid)
          AND i.journal_entry_id = je.id
          AND i.status NOT IN ('draft', 'cancelled')
      )
      AND NOT EXISTS (
        SELECT 1
        FROM public.invoice_payments ip
        JOIN public.invoices ipi ON ipi.id = ip.invoice_id
        WHERE ip.company_id = CAST(:company_id AS uuid)
          AND ip.journal_entry_id = je.id
          AND ipi.status NOT IN ('draft', 'cancelled')
      )
      AND (CAST(:since AS date) IS NULL OR je.entry_date >= CAST(:since AS date))
    GROUP BY je.id
    HAVING round(coalesce(sum(l.debit_amount), 0), 2) >= :min_amount
  ),
  page AS (
    SELECT * FROM candidates
    ORDER BY entry_date DESC, voucher_number DESC, id DESC
    LIMIT :limit OFFSET :offset
  )
  -- One row per page entry, or one row of NULLs for an empty page, each carrying the filtered total.
  SELECT (SELECT count(*) FROM candidates) AS total_count, p.*
  FROM (SELECT 1) AS one
  LEFT JOIN page p ON true
  ORDER BY p.entry_date DESC, p.voucher_number DESC, p.id DESC
""")


async def verifikat_without_documents(
  session: AsyncSession,
  company_id: UUID | str | None,
  since: date | str | None = None,
  min_amount: Decimal | int | str | None = 0,
  limit: int | None = 20,
  offset: int | None = 0,
) -> VerifikatWithoutDocumentsResult:
  """One page of posted verifikat without underlag, with the filter-respecting total."""
  cid = str(company_id) if company_id is not None else None
  if (await session.execute(_FORBIDDEN, {"company_id": cid})).scalar_one():
    return {"ok": False, "code": FORBIDDEN_CODE}

  page_limit = min(max(20 if limit is None else limit, 1), 100)
  page_offset = max(0 if offset is None else offset, 0)
  minimum = max(Decimal(0) if min_amount is None else Decimal(str(min_amount)), Decimal(0))
  since_date = date.fromisoformat(since) if isinstance(since, str) else since

  params: dict[str, Any] = {
    "company_id": cid,
    "needs_doc": list(NEEDS_DOC_SOURCE_TYPES),
    "since": since_date,
    "min_amount": minimum,
    "limit": page_limit,
    "offset": page_offset,
  }
  result = (await session.execute(_PAGE, params)).mappings().all()
  total = int(result[0]["total_count"])
  rows = [r for r in result if r["id"] is not None]

  return {
    "ok": True,
    "total_count": total,
    "verifikat": [
      {
        "journal_entry_id": str(r["id"]),
        "voucher_series": r["voucher_series"],
        "voucher_number": r["voucher_number"],
        "entry_date": r["entry_date"].isoformat(),
        "description": r["description"],
        "source_type": r["source_type"],
        "gross_amount": r["gross_amount"],
      }
      for r in rows
    ],
  }
