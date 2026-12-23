"""Port of the `verifikat_without_documents(p_company_id, p_since, p_min_amount, p_limit, p_offset, p_until)` RPC (db_objects:
bookkeeping, python_service; mcp_optimization_plan P0-2), ported early by bookkeeping.tests.03. Its caller is the MCP
server's gnubok_list_verifikat_without_documents tool and the vat_close_check completeness count (mcp module).

One page of the company's posted verifikat that still lack underlag, newest first:

- Only source types whose affärshändelse requires an underlag (NEEDS_DOC_SOURCE_TYPES, lib/worklist/types.ts).
- No current-version document of the company's own, no journal_entry_no_doc_required waiver.
- No BFL 5 kap 7 § hänvisning: a supplier invoice (registration, payment or a supplier_invoice_payments row) whose
  source document is ANCHORED to a verifikat, or an ISSUED customer invoice (or its payment row) that points at it.
- `since` and `until` filter entry_date, `min_amount` filters the gross amount (the debit sum less every self-assessed
  output VAT leg, floored at zero and rounded to öre) in SQL, so `total_count` respects it and consecutive pages are
  disjoint and complete.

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
  -- The company's posted verifikat whose affärshändelse requires an underlag, read once. Each NOT EXISTS below is one
  -- hash anti join against a company-scoped set, and lines are summed only for the verifikat left over.
  WITH needs_doc AS MATERIALIZED (
    SELECT je.id, je.voucher_number, je.entry_date
    FROM public.journal_entries je
    WHERE je.company_id = CAST(:company_id AS uuid)
      AND je.status = 'posted'
      AND je.source_type = ANY(:needs_doc)
      AND (CAST(:since AS date) IS NULL OR je.entry_date >= CAST(:since AS date))
      AND (CAST(:until AS date) IS NULL OR je.entry_date <= CAST(:until AS date))
  ),
  -- Superseded document versions do not satisfy BFL underlag, and only the company's own documents count.
  current_documents AS MATERIALIZED (
    SELECT d.journal_entry_id
    FROM public.document_attachments d
    WHERE d.company_id = CAST(:company_id AS uuid)
      AND d.journal_entry_id IS NOT NULL
      AND d.is_current_version = true
  ),
  -- Supplier invoices whose source document is ANCHORED (journal_entry_id set): only those sit behind the WORM guards.
  supplier_invoices_with_document AS MATERIALIZED (
    SELECT si.id, si.registration_journal_entry_id, si.payment_journal_entry_id
    FROM public.supplier_invoices si
    JOIN public.document_attachments sd ON sd.id = si.document_id
    WHERE si.company_id = CAST(:company_id AS uuid)
      AND sd.journal_entry_id IS NOT NULL
  ),
  -- ISSUED invoices: a draft or cancelled invoice is no document (NON_ISSUED_INVOICE_STATUSES).
  issued_invoices AS MATERIALIZED (
    SELECT i.id, i.journal_entry_id
    FROM public.invoices i
    WHERE i.company_id = CAST(:company_id AS uuid)
      AND i.status NOT IN ('draft', 'cancelled')
  ),
  missing AS MATERIALIZED (
    SELECT n.*
    FROM needs_doc n
    WHERE NOT EXISTS (SELECT 1 FROM current_documents d WHERE d.journal_entry_id = n.id)
      -- Explicitly waived (e.g. internal transfers).
      AND NOT EXISTS (
        SELECT 1 FROM public.journal_entry_no_doc_required x
        WHERE x.company_id = CAST(:company_id AS uuid) AND x.journal_entry_id = n.id
      )
      -- BFL 5 kap 7 § hänvisning, supplier side: registration, payment, and partial payments through their rows.
      AND NOT EXISTS (SELECT 1 FROM supplier_invoices_with_document s WHERE s.registration_journal_entry_id = n.id)
      AND NOT EXISTS (SELECT 1 FROM supplier_invoices_with_document s WHERE s.payment_journal_entry_id = n.id)
      AND NOT EXISTS (
        SELECT 1
        FROM public.supplier_invoice_payments sip
        JOIN supplier_invoices_with_document s ON s.id = sip.supplier_invoice_id
        WHERE sip.journal_entry_id = n.id
      )
      -- Customer side (#2298): an issued invoice, or its payment row, backs the entry it points at.
      AND NOT EXISTS (SELECT 1 FROM issued_invoices i WHERE i.journal_entry_id = n.id)
      AND NOT EXISTS (
        SELECT 1
        FROM public.invoice_payments ip
        JOIN issued_invoices i ON i.id = ip.invoice_id
        WHERE ip.company_id = CAST(:company_id AS uuid) AND ip.journal_entry_id = n.id
      )
  ),
  -- The verifikat whose gross amount is needed: with a min_amount every missing one, without it the page alone (every
  -- gross amount passes a zero minimum).
  scope AS (
    SELECT m.* FROM missing m WHERE CAST(:min_amount AS numeric) > 0
    UNION ALL
    SELECT p.*
    FROM (
      SELECT m.* FROM missing m
      WHERE CAST(:min_amount AS numeric) = 0
      ORDER BY m.entry_date DESC, m.voucher_number DESC, m.id DESC
      LIMIT CAST(:limit AS int) OFFSET CAST(:offset AS int)
    ) p
  ),
  candidates AS (
    SELECT
      s.id,
      s.voucher_number,
      s.entry_date,
      -- The debit total less every self-assessed output VAT leg (reverse charge 2614/2624/2634, import 2615/2625/2635):
      -- each inflates the total by its own amount. Floored at zero: such moms alone moved no money.
      round(greatest(
        coalesce(sum(l.debit_amount), 0)
          - coalesce(sum(l.debit_amount + l.credit_amount) FILTER (
              WHERE l.account_number IN ('2614', '2624', '2634', '2615', '2625', '2635')
            ), 0),
        0
      ), 2) AS gross_amount
    FROM scope s
    LEFT JOIN public.journal_entry_lines l ON l.journal_entry_id = s.id
    GROUP BY s.id, s.voucher_number, s.entry_date
  ),
  -- min_amount filters on the gross_amount the rows report, so the filter, the total and the page cannot disagree.
  matching AS (
    SELECT * FROM candidates WHERE gross_amount >= CAST(:min_amount AS numeric)
  ),
  total AS (
    SELECT CASE WHEN CAST(:min_amount AS numeric) > 0 THEN (SELECT count(*) FROM matching) ELSE (SELECT count(*) FROM missing) END AS n
  ),
  page AS (
    SELECT * FROM matching
    ORDER BY entry_date DESC, voucher_number DESC, id DESC
    -- Without a min_amount the scope already is the page.
    LIMIT CAST(:limit AS int) OFFSET CASE WHEN CAST(:min_amount AS numeric) > 0 THEN CAST(:offset AS int) ELSE 0 END
  )
  -- One row per page entry, or one row of NULLs for an empty page, each carrying the filtered total.
  SELECT (SELECT n FROM total) AS total_count,
         p.id, je.voucher_series, p.voucher_number, p.entry_date, je.description, je.source_type, p.gross_amount
  FROM (SELECT 1) AS one
  LEFT JOIN page p ON true
  LEFT JOIN public.journal_entries je ON je.id = p.id
  ORDER BY p.entry_date DESC, p.voucher_number DESC, p.id DESC
""")


async def verifikat_without_documents(
  session: AsyncSession,
  company_id: UUID | str | None,
  since: date | str | None = None,
  min_amount: Decimal | int | str | None = 0,
  limit: int | None = 20,
  offset: int | None = 0,
  until: date | str | None = None,
) -> VerifikatWithoutDocumentsResult:
  """One page of posted verifikat without underlag, with the filter-respecting total."""
  cid = str(company_id) if company_id is not None else None
  if (await session.execute(_FORBIDDEN, {"company_id": cid})).scalar_one():
    return {"ok": False, "code": FORBIDDEN_CODE}

  page_limit = min(max(20 if limit is None else limit, 1), 100)
  page_offset = max(0 if offset is None else offset, 0)
  minimum = max(Decimal(0) if min_amount is None else Decimal(str(min_amount)), Decimal(0))

  params: dict[str, Any] = {
    "company_id": cid,
    "needs_doc": list(NEEDS_DOC_SOURCE_TYPES),
    "since": date.fromisoformat(since) if isinstance(since, str) else since,
    "until": date.fromisoformat(until) if isinstance(until, str) else until,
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
