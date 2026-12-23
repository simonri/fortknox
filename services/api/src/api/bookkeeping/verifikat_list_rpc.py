"""Ports of the verifikat list's two paging RPCs (db_objects: bookkeeping, python_service), ported early by
bookkeeping.delta.04 for the journal list route and the bulk "Inget underlag krävs" route:

- `list_verifikat_missing_underlag`: the verifikat_without_documents predicate narrowed by the list's filters, sorted
  and paged in one statement (migration 20261023001000).
- `list_verifikat_by_amount`: the direct list query's filters one for one, sorted by the amount the Belopp column
  shows (crm#1280).

Both return the RPC's jsonb as a dict: `{ok: True, total_count, ids}` or `{ok: False, code}`. Their helper
`verifikat_display_amounts` (the one SQL body of the Belopp rule, voucherDisplayAmount) is the `_DISPLAY_AMOUNT` join
below (platform's db_objects row: no SQL function, it moves with these RPCs).

Tenancy: the SQL was SECURITY DEFINER and refused an anon/authenticated caller who is not a member of the company;
here a signed-in caller (`app.current_user_id()` set) is that JWT caller and the user-less server path is the service
role (DECISIONS, platform.tests.02).
"""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any, NotRequired, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.service import NEEDS_DOC_SOURCE_TYPES

# 1,000 = the most rows one list request carries (MAX_ROWS_PER_REQUEST).
_LIMIT_CEILING = 1000
_MAX_ORDER_TERMS = 8

# The order tokens map to constant SQL fragments: no caller text ever reaches the statement.
_ORDER_FRAGMENTS = {
  f"{column}.{direction}": f"{column} {direction.upper()}"
  for column in ("entry_date", "voucher_series", "voucher_number", "description", "display_amount", "id")
  for direction in ("asc", "desc")
}

# verifikat_display_amounts, per row of `m`: the omslutning (sum of debit lines, rounded to öre) is the fallback; an
# opening-balance voucher always shows it; money accounts are BAS 19xx plus every ledger the company keeps a cash
# account on; exactly one line on a money account, with a non-zero net, shows that line's absolute net, unless another
# class 1 (asset) line sits on the money line's side (a split settlement), which falls back.
_DISPLAY_AMOUNT = """
  LEFT JOIN LATERAL (
    SELECT
      CASE
        WHEN e.source_type = 'opening_balance' THEN t.debit_total
        WHEN t.money_lines <> 1 THEN t.debit_total
        WHEN round(abs(t.money_net), 2) = 0 THEN t.debit_total
        WHEN t.money_net > 0 AND t.other_asset_debit THEN t.debit_total
        WHEN t.money_net < 0 AND t.other_asset_credit THEN t.debit_total
        ELSE round(abs(t.money_net), 2)
      END AS display_amount
    FROM cash
    CROSS JOIN public.journal_entries e
    CROSS JOIN LATERAL (
      SELECT
        round(coalesce(sum(l.debit), 0), 2) AS debit_total,
        count(*) FILTER (WHERE l.is_money) AS money_lines,
        sum(l.debit - l.credit) FILTER (WHERE l.is_money) AS money_net,
        coalesce(bool_or(NOT l.is_money AND l.debit > 0 AND left(l.account_number, 1) = '1'), false) AS other_asset_debit,
        coalesce(bool_or(NOT l.is_money AND l.credit > 0 AND left(l.account_number, 1) = '1'), false) AS other_asset_credit
      FROM (
        SELECT
          jel.account_number,
          coalesce(jel.debit_amount, 0) AS debit,
          coalesce(jel.credit_amount, 0) AS credit,
          (jel.account_number ~ '^19[0-9]{2}$' OR jel.account_number = ANY (cash.ledgers)) AS is_money
        FROM public.journal_entry_lines jel
        WHERE jel.journal_entry_id = e.id
      ) l
    ) t
    WHERE e.company_id = :c AND e.id = m.id
  ) a ON true
"""

_CASH = """
  cash AS (
    SELECT ARRAY(
      SELECT ca.ledger_account FROM public.cash_accounts ca WHERE ca.company_id = :c AND ca.ledger_account IS NOT NULL
    ) AS ledgers
  )
"""


class VerifikatPageResult(TypedDict):
  ok: bool
  code: NotRequired[str]
  total_count: NotRequired[int]
  ids: NotRequired[list[str]]


def _clamp(limit: int | None, offset: int | None) -> tuple[int, int]:
  return min(max(50 if limit is None else limit, 1), _LIMIT_CEILING), max(offset or 0, 0)


def _order_sql(order: Sequence[str] | None) -> str | None:
  terms: list[str] = []
  for token in order or ():
    fragment = _ORDER_FRAGMENTS.get(token)
    if fragment is None:
      return None
    terms.append(fragment)
  # A total order whatever the caller sent: ids are unique.
  return ", ".join([*terms, "id ASC"])


async def _forbidden(session: AsyncSession, company_id: UUID | str | None) -> bool:
  return bool(
    (
      await session.execute(
        text("""
          SELECT app.current_user_id() IS NOT NULL
                 AND (CAST(:c AS uuid) IS NULL OR NOT public.caller_is_company_member(CAST(:c AS uuid)))
        """),
        {"c": str(company_id) if company_id is not None else None},
      )
    ).scalar_one()
  )


async def _page(session: AsyncSession, set_sql: str, order_sql: str, with_amount: bool, params: dict[str, Any]) -> VerifikatPageResult:
  ranked = f"SELECT m.*, a.display_amount FROM matching m {_DISPLAY_AMOUNT}" if with_amount else "SELECT m.*, NULL::numeric AS display_amount FROM matching m"
  row = (
    await session.execute(
      text(f"""
        WITH {_CASH},
        {set_sql},
        ranked AS ({ranked}),
        page AS (SELECT * FROM ranked ORDER BY {order_sql} LIMIT :limit OFFSET :offset)
        SELECT (SELECT count(*) FROM matching) AS total_count,
               coalesce(ARRAY(SELECT id FROM page ORDER BY {order_sql}), ARRAY[]::uuid[]) AS ids
      """),
      params,
    )
  ).one()
  return {"ok": True, "total_count": int(row.total_count), "ids": [str(i) for i in row.ids]}


async def list_verifikat_missing_underlag(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  period_id: str | None = None,
  series: str | None = None,
  date_from: str | None = None,
  date_to: str | None = None,
  search_pattern: str | None = None,
  search_voucher_series: str | None = None,
  search_voucher_number: int | None = None,
  order: Sequence[str] | None = None,
  limit: int | None = 50,
  offset: int | None = 0,
) -> VerifikatPageResult:
  """list_verifikat_missing_underlag: one page of ids of the posted verifikat that lack underlag, with the full
  filtered total."""
  if await _forbidden(session, company_id):
    return {"ok": False, "code": "LIST_VERIFIKAT_MISSING_UNDERLAG_FORBIDDEN"}
  if len(order or ()) > _MAX_ORDER_TERMS:
    return {"ok": False, "code": "LIST_VERIFIKAT_MISSING_UNDERLAG_INVALID_ORDER"}
  order_sql = _order_sql(order)
  if order_sql is None:
    return {"ok": False, "code": "LIST_VERIFIKAT_MISSING_UNDERLAG_INVALID_ORDER"}
  # The amount the Belopp column shows, only when the sort asks for it.
  with_amount = any(token.startswith("display_amount.") for token in order or ())
  v_limit, v_offset = _clamp(limit, offset)
  set_sql = """
    matching AS MATERIALIZED (
      SELECT je.id, je.entry_date, je.voucher_series, je.voucher_number, je.description
      FROM public.journal_entries je
      WHERE je.company_id = :c
        AND je.status = 'posted'
        -- Only source types whose affärshändelse requires an underlag (NEEDS_DOC_SOURCE_TYPES).
        AND je.source_type = ANY(:needs_doc)
        -- Superseded document versions do not satisfy BFL underlag.
        AND NOT EXISTS (
          SELECT 1 FROM public.document_attachments d
          WHERE d.company_id = :c AND d.journal_entry_id = je.id AND d.is_current_version = true
        )
        -- Explicitly waived ("Inget underlag krävs").
        AND NOT EXISTS (
          SELECT 1 FROM public.journal_entry_no_doc_required x WHERE x.company_id = :c AND x.journal_entry_id = je.id
        )
        -- BFL 5 kap 7 § hänvisning, supplier side: a supplier invoice whose retained document is ANCHORED to a
        -- journal entry covers both its registration and its payment verifikat.
        AND NOT EXISTS (
          SELECT 1
          FROM public.supplier_invoices si
          JOIN public.document_attachments sd ON sd.id = si.document_id
          WHERE si.company_id = :c
            AND sd.journal_entry_id IS NOT NULL
            AND (si.registration_journal_entry_id = je.id OR si.payment_journal_entry_id = je.id)
        )
        -- Partial payments link through supplier_invoice_payments.
        AND NOT EXISTS (
          SELECT 1
          FROM public.supplier_invoice_payments sip
          JOIN public.supplier_invoices sip_si ON sip_si.id = sip.supplier_invoice_id
          JOIN public.document_attachments sipd ON sipd.id = sip_si.document_id
          WHERE sip.journal_entry_id = je.id AND sip_si.company_id = :c AND sipd.journal_entry_id IS NOT NULL
        )
        -- BFL 5 kap 7 § hänvisning, customer side (#2298): an ISSUED register invoice pointing at the entry.
        AND NOT EXISTS (
          SELECT 1 FROM public.invoices i
          WHERE i.company_id = :c AND i.journal_entry_id = je.id AND i.status NOT IN ('draft', 'cancelled')
        )
        AND NOT EXISTS (
          SELECT 1
          FROM public.invoice_payments ip
          JOIN public.invoices ipi ON ipi.id = ip.invoice_id
          WHERE ip.company_id = :c AND ip.journal_entry_id = je.id AND ipi.status NOT IN ('draft', 'cancelled')
        )
        -- The list's filters.
        AND (CAST(CAST(:period AS text) AS uuid) IS NULL OR je.fiscal_period_id = CAST(CAST(:period AS text) AS uuid))
        AND (CAST(:series AS text) IS NULL OR je.voucher_series = CAST(:series AS text))
        AND (CAST(CAST(:date_from AS text) AS date) IS NULL OR je.entry_date >= CAST(CAST(:date_from AS text) AS date))
        AND (CAST(CAST(:date_to AS text) AS date) IS NULL OR je.entry_date <= CAST(CAST(:date_to AS text) AS date))
        -- Same search as the direct list query: the description, and a voucher-label needle also matches series +
        -- number.
        AND (
          CAST(:pattern AS text) IS NULL
          OR je.description ILIKE CAST(:pattern AS text)
          OR (CAST(:vs AS text) IS NOT NULL AND je.voucher_series = CAST(:vs AS text) AND je.voucher_number = CAST(:vn AS integer))
        )
    )
  """
  return await _page(
    session,
    set_sql,
    order_sql,
    with_amount,
    {
      "c": str(company_id),
      "needs_doc": list(NEEDS_DOC_SOURCE_TYPES),
      "period": period_id,
      "series": series,
      "date_from": date_from,
      "date_to": date_to,
      "pattern": search_pattern,
      "vs": search_voucher_series,
      "vn": search_voucher_number,
      "limit": v_limit,
      "offset": v_offset,
    },
  )


async def list_verifikat_by_amount(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  period_id: str | None = None,
  status: str | None = None,
  exclude_draft: bool | None = False,
  date_from: str | None = None,
  date_to: str | None = None,
  series: str | None = None,
  search_pattern: str | None = None,
  search_voucher_series: str | None = None,
  search_voucher_number: int | None = None,
  search_account: str | None = None,
  search_amount: Decimal | None = None,
  search_date_from: str | None = None,
  search_date_to: str | None = None,
  hide_reversed: bool | None = False,
  collapse_corrections: bool | None = False,
  order: Sequence[str] | None = None,
  limit: int | None = 50,
  offset: int | None = 0,
) -> VerifikatPageResult:
  """list_verifikat_by_amount: the verifikat list sorted by Belopp; the list's filters, the amounts of the matching
  set in one pass, the list's sort and one page."""
  if await _forbidden(session, company_id):
    return {"ok": False, "code": "LIST_VERIFIKAT_BY_AMOUNT_FORBIDDEN"}
  if len(order or ()) > _MAX_ORDER_TERMS:
    return {"ok": False, "code": "LIST_VERIFIKAT_BY_AMOUNT_INVALID_ORDER"}
  order_sql = _order_sql(order)
  if order_sql is None:
    return {"ok": False, "code": "LIST_VERIFIKAT_BY_AMOUNT_INVALID_ORDER"}
  v_limit, v_offset = _clamp(limit, offset)
  # The filters are the direct list query's one for one, with its NULL semantics.
  set_sql = """
    folded AS MATERIALIZED (
      -- The originals a posted correction replaced, when the caller folds them, over every year.
      SELECT x.correction_of_id AS id
      FROM public.journal_entries x
      WHERE CAST(:collapse AS boolean)
        AND x.company_id = :c
        AND x.source_type = 'correction'
        AND x.status = 'posted'
        AND x.correction_of_id IS NOT NULL
    ),
    matching AS MATERIALIZED (
      SELECT je.id, je.entry_date, je.voucher_series, je.voucher_number, je.description
      FROM public.journal_entries je
      WHERE je.company_id = :c
        AND (CAST(CAST(:period AS text) AS uuid) IS NULL OR je.fiscal_period_id = CAST(CAST(:period AS text) AS uuid))
        -- An explicit status, else everything but cancelled (and drafts when excluded).
        AND (CAST(:status AS text) IS NULL OR je.status = CAST(:status AS text))
        AND (CAST(:status AS text) IS NOT NULL OR je.status <> 'cancelled')
        AND (CAST(:status AS text) IS NOT NULL OR NOT CAST(:exclude_draft AS boolean) OR je.status <> 'draft')
        AND (CAST(CAST(:date_from AS text) AS date) IS NULL OR je.entry_date >= CAST(CAST(:date_from AS text) AS date))
        AND (CAST(CAST(:date_to AS text) AS date) IS NULL OR je.entry_date <= CAST(CAST(:date_to AS text) AS date))
        AND (CAST(:series AS text) IS NULL OR je.voucher_series = CAST(:series AS text))
        -- The search: the text, and each other reading of the needle as an arm next to it (applyVerifikatSearch).
        AND (
          CAST(:pattern AS text) IS NULL
          OR je.description ILIKE CAST(:pattern AS text)
          OR (CAST(:vs AS text) IS NOT NULL AND je.voucher_series = CAST(:vs AS text) AND je.voucher_number = CAST(:vn AS integer))
          OR (CAST(:account AS text) IS NOT NULL AND EXISTS (
            SELECT 1 FROM public.journal_entry_lines l
            WHERE l.journal_entry_id = je.id AND l.account_number = CAST(:account AS text)
          ))
          OR (CAST(:amount AS numeric) IS NOT NULL AND EXISTS (
            SELECT 1 FROM public.journal_entry_lines l
            WHERE l.journal_entry_id = je.id
              AND (l.debit_amount = CAST(:amount AS numeric) OR l.credit_amount = CAST(:amount AS numeric))
          ))
          OR (CAST(CAST(:search_from AS text) AS date) IS NOT NULL
              AND je.entry_date >= CAST(CAST(:search_from AS text) AS date) AND je.entry_date <= CAST(CAST(:search_to AS text) AS date))
        )
        -- Every makulerad pair hidden: the reversed original and the storno.
        AND (NOT CAST(:hide_reversed AS boolean) OR (je.status <> 'reversed' AND je.source_type <> 'storno'))
        -- A corrected original and its storno folded; a storno nothing corrected stays.
        AND (NOT CAST(:collapse AS boolean) OR (
          je.id NOT IN (SELECT f.id FROM folded f)
          AND (je.source_type <> 'storno' OR je.reverses_id IS NULL OR je.reverses_id NOT IN (SELECT f.id FROM folded f))
        ))
    )
  """
  return await _page(
    session,
    set_sql,
    order_sql,
    True,
    {
      "c": str(company_id),
      "period": period_id,
      "status": status,
      "exclude_draft": bool(exclude_draft),
      "date_from": date_from,
      "date_to": date_to,
      "series": series,
      "pattern": search_pattern,
      "vs": search_voucher_series,
      "vn": search_voucher_number,
      "account": search_account,
      "amount": search_amount,
      "search_from": search_date_from,
      "search_to": search_date_to,
      "hide_reversed": bool(hide_reversed),
      "collapse": bool(collapse_corrections),
      "limit": v_limit,
      "offset": v_offset,
    },
  )
