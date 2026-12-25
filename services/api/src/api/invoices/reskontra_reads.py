"""The kundreskontra read (migration 20261023093950): get_ar_ledger_invoices, the RPC behind
src/lib/reports/ar-ledger-invoices.ts, with its SQL kept as Accounted wrote it. It was SECURITY
INVOKER: a signed-in user who is not a member of the company reads nothing."""

import json
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_POPULATION = text("""
  WITH population AS MATERIALIZED (
    SELECT i.id, i.customer_id, i.invoice_number, i.external_invoice_number, i.invoice_date,
           i.due_date, i.status, i.total, i.paid_amount, i.currency, i.exchange_rate,
           i.deduction_total, i.deduction_reclaimed_total, i.paid_at, i.journal_entry_id
    FROM invoices i
    WHERE i.company_id = CAST(:company_id AS uuid)
      AND (app.current_user_id() IS NULL OR public.caller_is_company_member(i.company_id))
      -- Proformas, delivery notes and quotes are never receivables.
      AND i.document_type = 'invoice'
      AND (CAST(:customer_id AS uuid) IS NULL OR i.customer_id = CAST(:customer_id AS uuid))
      AND CASE
            WHEN CAST(:as_of_date AS date) IS NULL THEN
              -- AR_LEDGER_STATUSES, plus paid invoices whose ROT/RUT
              -- deduction Skatteverket may still owe.
              i.status IN ('sent', 'overdue', 'partially_paid', 'credited')
              OR (i.status = 'paid' AND i.deduction_total > 0)
            ELSE
              -- COLLATE "C" (the same equality) keeps the planner from
              -- ANDing the company index with the status index, which
              -- matches nearly every row and only adds work.
              (i.status COLLATE "C") IN ('sent', 'overdue', 'partially_paid', 'credited', 'paid', 'written_off')
              AND i.invoice_date <= CAST(:as_of_date AS date)
          END
      AND NOT (i.status = 'credited' AND i.total < 0)
      AND NOT (
        CAST(:as_of_date AS date) IS NOT NULL
        AND i.status = 'written_off'
        AND EXISTS (
          SELECT 1
          FROM invoice_write_offs w
          WHERE w.company_id = CAST(:company_id AS uuid)
            AND w.invoice_id = i.id
            AND w.kind = 'confirmed'
            AND w.entry_date <= CAST(:as_of_date AS date)
            AND NOT EXISTS (
              SELECT 1
              FROM invoice_write_offs a
              WHERE a.company_id = CAST(:company_id AS uuid)
                AND a.kind = 'annulled'
                AND a.reverses_id = w.id
                AND a.entry_date <= CAST(:as_of_date AS date)
            )
        )
      )
  ),
  payments AS (
    SELECT ip.invoice_id,
           coalesce(sum(ip.amount) FILTER (WHERE ip.payment_date <= CAST(:as_of_date AS date)), 0) AS paid_through,
           coalesce(bool_and(ip.amount = round(ip.amount, 2)) FILTER (WHERE ip.payment_date <= CAST(:as_of_date AS date)), true) AS in_ore
    FROM invoice_payments ip
    WHERE CAST(:as_of_date AS date) IS NOT NULL
      AND ip.company_id = CAST(:company_id AS uuid)
    GROUP BY ip.invoice_id
  ),
  survivors AS (
    SELECT p.*, pay.invoice_id IS NOT NULL AS has_payment_rows
    FROM population p
    LEFT JOIN payments pay ON pay.invoice_id = p.id
    WHERE NOT coalesce(
      CASE
        WHEN CAST(:as_of_date AS date) IS NOT NULL THEN
          p.status = 'paid'
          AND p.deduction_total <= 0
          AND p.total >= 0
          AND CASE
                WHEN pay.invoice_id IS NOT NULL THEN
                  p.total = round(p.total, 2) AND pay.in_ore AND pay.paid_through = p.total
                ELSE
                  p.paid_amount = p.total
                  AND (p.paid_at IS NULL
                       -- The walk compares the date part of paid_at as
                       -- PostgREST prints it, in the session time zone.
                       OR left(to_json(p.paid_at) #>> '{}', 10) COLLATE "C" <= CAST(:as_of_date AS date)::text COLLATE "C")
              END
        ELSE
          -- Live: a paid ROT/RUT invoice whose Skatteverket share is paid
          -- out. Its open share (skatteverket-share.ts) is zero exactly
          -- when its settled begäran items reach the claim, the deduction
          -- not reclaimed; every amount there is in whole öre.
          p.status = 'paid'
          AND p.deduction_total > 0
          AND p.total >= 0
          AND (
            SELECT coalesce(sum(
                     CASE
                       WHEN rq.status = 'paid' THEN greatest(0, p.deduction_total - p.deduction_reclaimed_total)
                       ELSE coalesce(it.decided_amount, 0)
                     END), 0)
            FROM rot_rut_payout_request_items it
            JOIN rot_rut_payout_requests rq ON rq.id = it.request_id
            WHERE it.invoice_id = p.id
              AND rq.company_id = CAST(:company_id AS uuid)
              AND rq.settlement_journal_entry_id IS NOT NULL
          ) >= greatest(0, p.deduction_total - p.deduction_reclaimed_total)
      END,
      false
    )
  ),
  customer_order AS (
    -- uuid has no min(); its text form sorts the same under "C".
    SELECT coalesce(p.customer_id, '00000000-0000-0000-0000-000000000000'::uuid) AS customer_key,
           min(p.id::text COLLATE "C") AS first_id
    FROM population p
    GROUP BY 1
  )
  SELECT coalesce(json_agg(row_to_json(r) ORDER BY o.first_id, s.id), '[]'::json)::text
  FROM survivors s
  JOIN customer_order o
    ON o.customer_key = coalesce(s.customer_id, '00000000-0000-0000-0000-000000000000'::uuid)
  CROSS JOIN LATERAL (
    SELECT s.id, s.customer_id,
           (SELECT c.name FROM customers c WHERE c.id = s.customer_id) AS customer_name,
           s.invoice_number, s.external_invoice_number, s.invoice_date, s.due_date, s.status,
           s.total, s.paid_amount, s.currency, s.exchange_rate, s.deduction_total,
           s.deduction_reclaimed_total, s.paid_at, s.journal_entry_id, s.has_payment_rows,
           -- As of a date: the amounts of the payment rows dated on or
           -- before it, in id order (fetchPaymentsAsOf's walk).
           CASE WHEN s.has_payment_rows THEN (
             SELECT coalesce(array_agg(ip.amount ORDER BY ip.id), '{}')
             FROM invoice_payments ip
             WHERE ip.company_id = CAST(:company_id AS uuid)
               AND ip.invoice_id = s.id
               AND ip.payment_date <= CAST(:as_of_date AS date)
           ) END AS payment_amounts,
           -- A credit note's verifikat linked as payment of other
           -- invoices (credit-note-settlement.ts reads these).
           CASE WHEN s.total < 0 AND s.journal_entry_id IS NOT NULL THEN (
             SELECT coalesce(json_agg(row_to_json(lr) ORDER BY lr.id), '[]'::json)
             FROM (
               SELECT l.id, l.invoice_id, l.journal_entry_id, l.amount, l.currency,
                      l.payment_exchange_rate, l.payment_date,
                      (SELECT json_build_object('invoice_date', li.invoice_date)
                       FROM invoices li
                       WHERE li.id = l.invoice_id) AS invoice
               FROM invoice_payments l
               WHERE l.company_id = CAST(:company_id AS uuid)
                 AND l.journal_entry_id = s.journal_entry_id
             ) lr
           ) END AS credit_links,
           -- The begäran items of a ROT/RUT invoice whose begäran has a
           -- settlement verifikat (skatteverket-share.ts reads these).
           CASE WHEN s.deduction_total > 0 THEN (
             SELECT coalesce(json_agg(row_to_json(pr) ORDER BY pr.id), '[]'::json)
             FROM (
               SELECT it.id, it.decided_amount, rq.status AS request_status,
                      (SELECT e.entry_date
                       FROM journal_entries e
                       WHERE e.id = rq.settlement_journal_entry_id) AS settlement_entry_date
               FROM rot_rut_payout_request_items it
               JOIN rot_rut_payout_requests rq ON rq.id = it.request_id
               WHERE it.invoice_id = s.id
                 AND rq.company_id = CAST(:company_id AS uuid)
                 AND rq.settlement_journal_entry_id IS NOT NULL
             ) pr
           ) END AS payout_items,
           -- One customer: the verifikat the invoice was booked by, the
           -- invoice engine's own (the latest when there are several) or
           -- else the one it is linked to (crm#1094).
           CASE WHEN CAST(:customer_id AS uuid) IS NOT NULL THEN coalesce(
             (SELECT json_build_object('id', e.id, 'voucher_number', e.voucher_number,
                                       'voucher_series', e.voucher_series, 'description', e.description)
              FROM journal_entries e
              WHERE e.company_id = CAST(:company_id AS uuid)
                AND e.source_type = 'invoice_created'
                AND e.source_id = s.id
                AND e.status IN ('posted', 'reversed')
              ORDER BY e.created_at DESC, e.id DESC
              LIMIT 1),
             (SELECT json_build_object('id', e.id, 'voucher_number', e.voucher_number,
                                       'voucher_series', e.voucher_series, 'description', e.description)
              FROM journal_entries e
              WHERE e.company_id = CAST(:company_id AS uuid)
                AND e.id = s.journal_entry_id
                AND e.status IN ('posted', 'reversed'))
           ) END AS voucher
  ) r
""")


async def get_ar_ledger_invoices(
  session: AsyncSession, company_id: UUID | str, as_of_date: str | None = None, customer_id: UUID | str | None = None
) -> list[dict[str, Any]]:
  """The kundreskontra's invoice rows: the live statuses (plus paid ROT/RUT invoices Skatteverket still owes on), or as
  of a date, rows the report would drop left out, in the report's first-seen customer order. Ids and dates are strings and
  amounts Decimals, as in the function's JSON."""
  answer = await session.execute(
    _POPULATION,
    {
      "company_id": str(company_id),
      "as_of_date": date.fromisoformat(as_of_date) if as_of_date else None,
      "customer_id": str(customer_id) if customer_id else None,
    },
  )
  return json.loads(answer.scalar_one(), parse_float=Decimal)
