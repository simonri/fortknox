"""The leverantörsreskontra population (port of the db_objects python_service `get_supplier_ledger_invoices`,
migration 20261023094010, with its TS caller's types in src/lib/reports/supplier-ledger-invoices.ts).

The supplier ledger, its 2440 reconciliation and the supplier drill-down read it; the rules stay with reports. As of a
date, paid invoices provably settled by it are left out (the ledger walk would drop them). The SQL is the function's own
body. It was SECURITY INVOKER: a signed-in user who is not a member of the company reads nothing.

A row has the TS interface's keys: ids and dates as strings, `paid_at` as the JSON text of the timestamptz, amounts as
Decimal, `payment_amounts` a list or None, `registration_entry` a dict or None.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_SUPPLIER_LEDGER_INVOICES = text("""
  WITH args AS (
    SELECT CAST(CAST(:as_of_date AS text) AS date) AS as_of_date, CAST(CAST(:supplier_id AS text) AS uuid) AS supplier_id
  ),
  population AS MATERIALIZED (
    SELECT si.id, si.supplier_id, si.supplier_invoice_number, si.arrival_number, si.invoice_date,
           si.due_date, si.status, si.total, si.paid_amount, si.remaining_amount, si.currency,
           si.exchange_rate, si.paid_at, si.registration_journal_entry_id
    FROM public.supplier_invoices si
    CROSS JOIN args a
    WHERE si.company_id = :company_id
      -- RLS on supplier_invoices (SECURITY INVOKER) in Accounted.
      AND (app.current_user_id() IS NULL OR public.caller_is_company_member(si.company_id))
      AND (a.supplier_id IS NULL OR si.supplier_id = a.supplier_id)
      AND CASE
            WHEN a.as_of_date IS NULL THEN
              si.status IN ('registered', 'approved', 'partially_paid', 'overdue')
            ELSE
              (si.status COLLATE "C") IN ('registered', 'approved', 'partially_paid', 'overdue', 'paid')
              AND si.invoice_date <= a.as_of_date
          END
  ),
  payments AS (
    SELECT sp.supplier_invoice_id,
           coalesce(sum(sp.amount) FILTER (WHERE sp.payment_date <= a.as_of_date), 0) AS paid_through,
           coalesce(bool_and(sp.amount = round(sp.amount, 2)) FILTER (WHERE sp.payment_date <= a.as_of_date), true) AS in_ore
    FROM public.supplier_invoice_payments sp
    CROSS JOIN args a
    WHERE a.as_of_date IS NOT NULL
      AND sp.company_id = :company_id
    GROUP BY sp.supplier_invoice_id
  ),
  survivors AS (
    SELECT p.*, pay.supplier_invoice_id IS NOT NULL AS has_payment_rows
    FROM population p
    CROSS JOIN args a
    LEFT JOIN payments pay ON pay.supplier_invoice_id = p.id
    WHERE NOT coalesce(
      a.as_of_date IS NOT NULL
      AND p.status = 'paid'
      -- A foreign invoice without a rate is counted as unconverted.
      AND NOT (coalesce(p.currency, '') NOT IN ('', 'SEK') AND NOT coalesce(p.exchange_rate > 0, false))
      AND CASE
            WHEN pay.supplier_invoice_id IS NOT NULL THEN
              p.total = round(p.total, 2) AND pay.in_ore AND pay.paid_through = p.total
            ELSE
              p.remaining_amount = 0
              AND (p.paid_at IS NULL
                   -- The walk compares the date part of paid_at as JSON prints it, in the session time zone.
                   OR left(to_json(p.paid_at) #>> '{}', 10) COLLATE "C" <= CAST(a.as_of_date AS text) COLLATE "C")
          END,
      false
    )
  )
  SELECT CAST(s.id AS text) AS id, CAST(s.supplier_id AS text) AS supplier_id,
         (SELECT sup.name FROM public.suppliers sup WHERE sup.id = s.supplier_id AND sup.company_id = :company_id) AS supplier_name,
         s.supplier_invoice_number, s.arrival_number, CAST(s.invoice_date AS text) AS invoice_date,
         CAST(s.due_date AS text) AS due_date, s.status, s.total, s.paid_amount, s.remaining_amount, s.currency,
         s.exchange_rate, to_json(s.paid_at) #>> '{}' AS paid_at,
         CAST(s.registration_journal_entry_id AS text) AS registration_journal_entry_id, s.has_payment_rows,
         -- As of a date: the amounts of the payment rows dated on or before it, in id order.
         CASE WHEN s.has_payment_rows THEN (
           SELECT coalesce(array_agg(sp.amount ORDER BY sp.id), '{}')
           FROM public.supplier_invoice_payments sp
           WHERE sp.company_id = :company_id
             AND sp.supplier_invoice_id = s.id
             AND sp.payment_date <= a.as_of_date
         ) END AS payment_amounts,
         -- One supplier: the registration verifikat, when posted.
         e.id IS NOT NULL AS has_entry, e.voucher_number, e.voucher_series, e.description, CAST(e.entry_date AS text) AS entry_date
  FROM survivors s
  CROSS JOIN args a
  LEFT JOIN public.journal_entries e
    ON a.supplier_id IS NOT NULL
   AND e.company_id = :company_id
   AND e.id = s.registration_journal_entry_id
   AND e.status IN ('posted', 'reversed')
  ORDER BY s.id
""")
_ENTRY_KEYS = ("voucher_number", "voucher_series", "description", "entry_date")


async def get_supplier_ledger_invoices(
  session: AsyncSession, company_id: UUID | str, as_of_date: str | None = None, supplier_id: UUID | str | None = None
) -> list[dict[str, Any]]:
  """The population, live or as of a date (`YYYY-MM-DD`), in id order. `supplier_id` narrows it to one supplier and
  fills `registration_entry`."""
  params = {"company_id": UUID(str(company_id)), "as_of_date": as_of_date, "supplier_id": str(supplier_id) if supplier_id is not None else None}
  rows: list[dict[str, Any]] = []
  for found in (await session.execute(_SUPPLIER_LEDGER_INVOICES, params)).mappings():
    row = dict(found)
    entry = {key: row.pop(key) for key in _ENTRY_KEYS}
    row["registration_entry"] = entry if row.pop("has_entry") else None
    rows.append(row)
  return rows
