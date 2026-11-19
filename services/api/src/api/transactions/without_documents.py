"""Port of the `transactions_without_documents(p_company_id, p_since, p_limit, p_offset)` RPC (db_objects: banking,
python_service), ported at the banking gate. Its callers are the MCP server's gnubok_list_transactions_without_documents
tool (mcp) and the missing-underlag surfaces.

One page of the company's bank transactions whose posted verifikat still lacks underlag, newest first. The predicate
is verifikat_without_documents' (api.bookkeeping.verifikat_without_documents): a posted entry of a source type that
needs underlag (the RPC's own list: manual, bank_transaction, supplier_invoice_registered, supplier_invoice_paid,
supplier_invoice_cash_payment, import, inbox_item), no current-version document_attachments row, no
journal_entry_no_doc_required waiver, and no BFL 5 kap 7 § hänvisning (a supplier invoice or its payment row whose
source document is anchored, or an issued customer invoice or its payment row). `since` filters transactions.date.

`limit` is clamped to 1..100 (NULL -> 20) and `offset` to >= 0. The return is the RPC's jsonb as a dict:
`{ok: True, total_count, transactions: [...]}`, or `{ok: False, code: 'TRANSACTIONS_WITHOUT_DOCUMENTS_FORBIDDEN'}`.

Tenancy: the SQL was SECURITY DEFINER and refused an anon/authenticated caller whose company was NULL or not among
user_company_ids(); the service role read any company (a NULL company then matched nothing). Here a signed-in caller
(`app.current_user_id()` set) is that JWT caller, and the user-less server path is the service role, as
verifikat_without_documents does (DECISIONS, platform.tests.02).
"""

from datetime import date
from decimal import Decimal
from typing import Any, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

FORBIDDEN_CODE = "TRANSACTIONS_WITHOUT_DOCUMENTS_FORBIDDEN"

# The RPC's literal source-type list (it has no webshop_order, unlike NEEDS_DOC_SOURCE_TYPES).
_SOURCE_TYPES: tuple[str, ...] = (
  "manual",
  "bank_transaction",
  "supplier_invoice_registered",
  "supplier_invoice_paid",
  "supplier_invoice_cash_payment",
  "import",
  "inbox_item",
)


class TransactionWithoutDocumentsRow(TypedDict):
  id: str
  transaction_id: str
  date: str
  description: str | None
  amount: Decimal
  currency: str | None
  merchant_name: str | None
  reference: str | None
  is_business: bool | None
  category: str | None
  journal_entry_id: str
  cash_account_id: str | None
  cash_account_ledger: str | None


class TransactionsWithoutDocumentsResult(TypedDict):
  ok: bool
  code: NotRequired[str]
  total_count: NotRequired[int]
  transactions: NotRequired[list[TransactionWithoutDocumentsRow]]


_FORBIDDEN = text("""
  SELECT app.current_user_id() IS NOT NULL
         AND (CAST(:company_id AS uuid) IS NULL
              OR NOT EXISTS (SELECT 1 FROM public.user_company_ids() AS c(id) WHERE c.id = CAST(:company_id AS uuid)))
""")

_PAGE = text("""
  WITH candidates AS (
    SELECT
      t.id,
      t.date,
      t.description,
      t.amount,
      t.currency,
      t.merchant_name,
      t.reference,
      t.is_business,
      t.category,
      t.journal_entry_id,
      t.cash_account_id,
      ca.ledger_account AS cash_account_ledger
    FROM public.transactions t
    JOIN public.journal_entries je ON je.id = t.journal_entry_id
    LEFT JOIN public.cash_accounts ca
      ON ca.id = t.cash_account_id
     AND ca.company_id = t.company_id
    WHERE t.company_id = CAST(:company_id AS uuid)
      AND je.status = 'posted'
      AND je.source_type = ANY(:source_types)
      AND NOT EXISTS (
        SELECT 1 FROM public.document_attachments d
        WHERE d.journal_entry_id = je.id AND d.is_current_version = true
      )
      AND NOT EXISTS (
        SELECT 1 FROM public.journal_entry_no_doc_required x
        WHERE x.journal_entry_id = je.id
      )
      AND NOT EXISTS (
        SELECT 1
        FROM public.supplier_invoices si
        JOIN public.document_attachments sd ON sd.id = si.document_id
        WHERE si.company_id = CAST(:company_id AS uuid)
          AND sd.journal_entry_id IS NOT NULL
          AND (si.registration_journal_entry_id = je.id
            OR si.payment_journal_entry_id = je.id)
      )
      AND NOT EXISTS (
        SELECT 1
        FROM public.supplier_invoice_payments sip
        JOIN public.supplier_invoices sip_si ON sip_si.id = sip.supplier_invoice_id
        JOIN public.document_attachments sipd ON sipd.id = sip_si.document_id
        WHERE sip.journal_entry_id = je.id
          AND sip_si.company_id = CAST(:company_id AS uuid)
          AND sipd.journal_entry_id IS NOT NULL
      )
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
      AND (CAST(:since AS date) IS NULL OR t.date >= CAST(:since AS date))
  ),
  page AS (
    SELECT * FROM candidates
    ORDER BY date DESC, id DESC
    LIMIT :limit OFFSET :offset
  )
  -- One row per page entry, or one row of NULLs for an empty page, each carrying the total.
  SELECT (SELECT count(*) FROM candidates) AS total_count, p.*
  FROM (SELECT 1) AS one
  LEFT JOIN page p ON true
  ORDER BY p.date DESC, p.id DESC
""")


def _str(value: Any) -> str | None:
  return str(value) if value is not None else None


async def transactions_without_documents(
  session: AsyncSession,
  company_id: UUID | str | None,
  since: date | str | None = None,
  limit: int | None = 20,
  offset: int | None = 0,
) -> TransactionsWithoutDocumentsResult:
  """One page of bank transactions whose posted verifikat lacks underlag, with the total."""
  cid = str(company_id) if company_id is not None else None
  if (await session.execute(_FORBIDDEN, {"company_id": cid})).scalar_one():
    return {"ok": False, "code": FORBIDDEN_CODE}

  params: dict[str, Any] = {
    "company_id": cid,
    "source_types": list(_SOURCE_TYPES),
    "since": date.fromisoformat(since) if isinstance(since, str) else since,
    "limit": min(max(20 if limit is None else limit, 1), 100),
    "offset": max(0 if offset is None else offset, 0),
  }
  result = (await session.execute(_PAGE, params)).mappings().all()
  total = int(result[0]["total_count"])
  rows = [r for r in result if r["id"] is not None]
  return {
    "ok": True,
    "total_count": total,
    "transactions": [
      {
        "id": str(r["id"]),
        "transaction_id": str(r["id"]),
        "date": r["date"].isoformat(),
        "description": r["description"],
        "amount": r["amount"],
        "currency": r["currency"],
        "merchant_name": r["merchant_name"],
        "reference": r["reference"],
        "is_business": r["is_business"],
        "category": r["category"],
        "journal_entry_id": str(r["journal_entry_id"]),
        "cash_account_id": _str(r["cash_account_id"]),
        "cash_account_ledger": r["cash_account_ledger"],
      }
      for r in rows
    ],
  }
