"""The kundreskontra population and the paid invoices' payment days (ports of the db_objects python_service rows
`get_ar_ledger_invoices`, migration 20261023093950, with its TS caller's types in src/lib/reports/ar-ledger-invoices.ts,
and `get_paid_invoice_days`, 20261023094020).

The AR ledger, its 1510/1513 reconciliation, the customer drill-down and the KPI report read them; the rules stay with
reports. Settled credit notes, invoices written off by the as-of date and paid invoices provably settled by it are left
out, and the rows come grouped per customer in the order an id-ordered walk of the whole population first meets each
customer. The SQL is the functions' own body. They were SECURITY INVOKER: a signed-in user who is not a member of the
company reads nothing.

A ledger row has the TS interface's keys: ids and dates as strings, `paid_at` as the JSON text of the timestamptz,
amounts as Decimal, `payment_amounts` a list or None, `credit_links` and `payout_items` lists of dicts or None, `voucher`
a dict or None.
"""

import json
from decimal import Decimal
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_AR_LEDGER_INVOICES = text("""
  WITH args AS (
    SELECT CAST(CAST(:as_of_date AS text) AS date) AS as_of_date, CAST(CAST(:customer_id AS text) AS uuid) AS customer_id
  ),
  population AS MATERIALIZED (
    SELECT i.id, i.customer_id, i.invoice_number, i.external_invoice_number, i.invoice_date,
           i.due_date, i.status, i.total, i.paid_amount, i.currency, i.exchange_rate,
           i.deduction_total, i.deduction_reclaimed_total, i.paid_at, i.journal_entry_id
    FROM public.invoices i
    CROSS JOIN args a
    WHERE i.company_id = :company_id
      -- RLS on invoices (SECURITY INVOKER) in Accounted.
      AND (app.current_user_id() IS NULL OR public.caller_is_company_member(i.company_id))
      -- Proformas, delivery notes and quotes are never receivables.
      AND i.document_type = 'invoice'
      AND (a.customer_id IS NULL OR i.customer_id = a.customer_id)
      AND CASE
            WHEN a.as_of_date IS NULL THEN
              -- AR_LEDGER_STATUSES, plus paid invoices whose ROT/RUT deduction Skatteverket may still owe.
              i.status IN ('sent', 'overdue', 'partially_paid', 'credited')
              OR (i.status = 'paid' AND i.deduction_total > 0)
            ELSE
              -- COLLATE "C" (the same equality) keeps the planner from ANDing the company index with the status index.
              (i.status COLLATE "C") IN ('sent', 'overdue', 'partially_paid', 'credited', 'paid', 'written_off')
              AND i.invoice_date <= a.as_of_date
          END
      AND NOT (i.status = 'credited' AND i.total < 0)
      AND NOT (
        a.as_of_date IS NOT NULL
        AND i.status = 'written_off'
        AND EXISTS (
          SELECT 1
          FROM public.invoice_write_offs w
          WHERE w.company_id = :company_id
            AND w.invoice_id = i.id
            AND w.kind = 'confirmed'
            AND w.entry_date <= a.as_of_date
            AND NOT EXISTS (
              SELECT 1
              FROM public.invoice_write_offs an
              WHERE an.company_id = :company_id
                AND an.kind = 'annulled'
                AND an.reverses_id = w.id
                AND an.entry_date <= a.as_of_date
            )
        )
      )
  ),
  payments AS (
    SELECT ip.invoice_id,
           coalesce(sum(ip.amount) FILTER (WHERE ip.payment_date <= a.as_of_date), 0) AS paid_through,
           coalesce(bool_and(ip.amount = round(ip.amount, 2)) FILTER (WHERE ip.payment_date <= a.as_of_date), true) AS in_ore
    FROM public.invoice_payments ip
    CROSS JOIN args a
    WHERE a.as_of_date IS NOT NULL
      AND ip.company_id = :company_id
    GROUP BY ip.invoice_id
  ),
  survivors AS (
    SELECT p.*, pay.invoice_id IS NOT NULL AS has_payment_rows
    FROM population p
    CROSS JOIN args a
    LEFT JOIN payments pay ON pay.invoice_id = p.id
    WHERE NOT coalesce(
      CASE
        WHEN a.as_of_date IS NOT NULL THEN
          p.status = 'paid'
          AND p.deduction_total <= 0
          AND p.total >= 0
          AND CASE
                WHEN pay.invoice_id IS NOT NULL THEN
                  p.total = round(p.total, 2) AND pay.in_ore AND pay.paid_through = p.total
                ELSE
                  p.paid_amount = p.total
                  AND (p.paid_at IS NULL
                       -- The walk compares the date part of paid_at as JSON prints it, in the session time zone.
                       OR left(to_json(p.paid_at) #>> '{}', 10) COLLATE "C" <= CAST(a.as_of_date AS text) COLLATE "C")
              END
        ELSE
          -- Live: a paid ROT/RUT invoice whose Skatteverket share is paid out. Its open share (skatteverket_share) is
          -- zero exactly when its settled begäran items reach the claim, the deduction not reclaimed.
          p.status = 'paid'
          AND p.deduction_total > 0
          AND p.total >= 0
          AND (
            SELECT coalesce(sum(
                     CASE
                       WHEN rq.status = 'paid' THEN greatest(0, p.deduction_total - p.deduction_reclaimed_total)
                       ELSE coalesce(it.decided_amount, 0)
                     END), 0)
            FROM public.rot_rut_payout_request_items it
            JOIN public.rot_rut_payout_requests rq ON rq.id = it.request_id
            WHERE it.invoice_id = p.id
              AND rq.company_id = :company_id
              AND rq.settlement_journal_entry_id IS NOT NULL
          ) >= greatest(0, p.deduction_total - p.deduction_reclaimed_total)
      END,
      false
    )
  ),
  customer_order AS (
    -- uuid has no min(); its text form sorts the same under "C".
    SELECT coalesce(p.customer_id, '00000000-0000-0000-0000-000000000000'::uuid) AS customer_key,
           min(CAST(p.id AS text) COLLATE "C") AS first_id
    FROM population p
    GROUP BY 1
  )
  SELECT CAST(s.id AS text) AS id, CAST(s.customer_id AS text) AS customer_id,
         (SELECT c.name FROM public.customers c WHERE c.id = s.customer_id AND c.company_id = :company_id) AS customer_name,
         s.invoice_number, s.external_invoice_number, CAST(s.invoice_date AS text) AS invoice_date,
         CAST(s.due_date AS text) AS due_date, s.status, s.total, s.paid_amount, s.currency, s.exchange_rate,
         s.deduction_total, s.deduction_reclaimed_total, to_json(s.paid_at) #>> '{}' AS paid_at,
         CAST(s.journal_entry_id AS text) AS journal_entry_id, s.has_payment_rows,
         -- As of a date: the amounts of the payment rows dated on or before it, in id order.
         CASE WHEN s.has_payment_rows THEN (
           SELECT coalesce(array_agg(ip.amount ORDER BY ip.id), '{}')
           FROM public.invoice_payments ip
           WHERE ip.company_id = :company_id
             AND ip.invoice_id = s.id
             AND ip.payment_date <= a.as_of_date
         ) END AS payment_amounts,
         -- A credit note's verifikat linked as payment of other invoices.
         CASE WHEN s.total < 0 AND s.journal_entry_id IS NOT NULL THEN (
           SELECT CAST(coalesce(json_agg(row_to_json(lr) ORDER BY lr.id), '[]'::json) AS text)
           FROM (
             SELECT l.id, l.invoice_id, l.journal_entry_id, l.amount, l.currency,
                    l.payment_exchange_rate, l.payment_date,
                    (SELECT json_build_object('invoice_date', li.invoice_date)
                     FROM public.invoices li
                     WHERE li.id = l.invoice_id AND li.company_id = :company_id) AS invoice
             FROM public.invoice_payments l
             WHERE l.company_id = :company_id
               AND l.journal_entry_id = s.journal_entry_id
           ) lr
         ) END AS credit_links,
         -- The begäran items of a ROT/RUT invoice whose begäran has a settlement verifikat.
         CASE WHEN s.deduction_total > 0 THEN (
           SELECT CAST(coalesce(json_agg(row_to_json(pr) ORDER BY pr.id), '[]'::json) AS text)
           FROM (
             SELECT it.id, it.decided_amount, rq.status AS request_status,
                    (SELECT e.entry_date
                     FROM public.journal_entries e
                     WHERE e.id = rq.settlement_journal_entry_id AND e.company_id = :company_id) AS settlement_entry_date
             FROM public.rot_rut_payout_request_items it
             JOIN public.rot_rut_payout_requests rq ON rq.id = it.request_id
             WHERE it.invoice_id = s.id
               AND rq.company_id = :company_id
               AND rq.settlement_journal_entry_id IS NOT NULL
           ) pr
         ) END AS payout_items,
         -- One customer: the verifikat the invoice was booked by, the invoice engine's own (the latest when there are
         -- several) or else the one it is linked to (crm#1094).
         CASE WHEN a.customer_id IS NOT NULL THEN CAST(coalesce(
           (SELECT json_build_object('id', e.id, 'voucher_number', e.voucher_number,
                                     'voucher_series', e.voucher_series, 'description', e.description)
            FROM public.journal_entries e
            WHERE e.company_id = :company_id
              AND e.source_type = 'invoice_created'
              AND e.source_id = s.id
              AND e.status IN ('posted', 'reversed')
            ORDER BY e.created_at DESC, e.id DESC
            LIMIT 1),
           (SELECT json_build_object('id', e.id, 'voucher_number', e.voucher_number,
                                     'voucher_series', e.voucher_series, 'description', e.description)
            FROM public.journal_entries e
            WHERE e.company_id = :company_id
              AND e.id = s.journal_entry_id
              AND e.status IN ('posted', 'reversed'))
         ) AS text) END AS voucher
  FROM survivors s
  CROSS JOIN args a
  JOIN customer_order o ON o.customer_key = coalesce(s.customer_id, '00000000-0000-0000-0000-000000000000'::uuid)
  ORDER BY o.first_id, s.id
""")
_AMOUNT_KEYS = ("amount", "payment_exchange_rate", "decided_amount")


def _facts(value: str | None) -> Any:
  """A JSON column with its amounts as Decimal."""
  if value is None:
    return None
  facts = json.loads(value, parse_float=Decimal)
  for fact in facts if isinstance(facts, list) else ():
    for key in _AMOUNT_KEYS:
      if fact.get(key) is not None:
        fact[key] = Decimal(fact[key])
  return facts


async def get_ar_ledger_invoices(
  session: AsyncSession, company_id: UUID | str, as_of_date: str | None = None, customer_id: UUID | str | None = None
) -> list[dict[str, Any]]:
  """The population, live or as of a date (`YYYY-MM-DD`). `customer_id` narrows it to one customer and fills `voucher`,
  the registration verifikat."""
  params = {"company_id": UUID(str(company_id)), "as_of_date": as_of_date, "customer_id": str(customer_id) if customer_id is not None else None}
  return [
    {**row, **{key: _facts(row[key]) for key in ("credit_links", "payout_items", "voucher")}}
    for row in (await session.execute(_AR_LEDGER_INVOICES, params)).mappings()
  ]


class PaidInvoiceDays(TypedDict):
  invoice_count: int
  total_days: int


_PAID_INVOICE_DAYS = text("""
  SELECT count(*) AS invoice_count,
         coalesce(sum(greatest(0, floor(
           (floor(extract(epoch FROM i.paid_at) * 1000)
             - CAST(i.invoice_date - DATE '1970-01-01' AS numeric) * 86400000)
           / 86400000
         ))), 0) AS total_days
  FROM public.invoices i
  WHERE i.company_id = :company_id
    -- RLS on invoices (SECURITY INVOKER) in Accounted.
    AND (app.current_user_id() IS NULL OR public.caller_is_company_member(i.company_id))
    AND i.status = 'paid'
    AND i.paid_at >= CAST(CAST(CAST(:from_date AS text) AS date) AS timestamptz)
    AND i.paid_at < CAST(CAST(CAST(:paid_before AS text) AS date) AS timestamptz)
""")


async def get_paid_invoice_days(session: AsyncSession, company_id: UUID | str, from_date: str, paid_before: str) -> PaidInvoiceDays:
  """The customer invoices paid from `from_date` and before `paid_before` (`YYYY-MM-DD`), and the sum of their payment
  days: whole days from the invoice date to paid_at at millisecond precision, never negative."""
  params = {"company_id": UUID(str(company_id)), "from_date": from_date, "paid_before": paid_before}
  row = (await session.execute(_PAID_INVOICE_DAYS, params)).one()
  return {"invoice_count": int(row.invoice_count), "total_days": int(row.total_days)}
