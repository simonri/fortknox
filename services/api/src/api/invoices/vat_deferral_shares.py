"""vat_invoice_deferral_shares with its helper vat_invoice_deferral_schedules (db_objects: invoicing, python_service):
which verifikat's interim lines the momsdeklaration reads as the sale a customer invoice deferred (29xx) or accrued (17xx)
with moms, and on which revenue account at which part (crm#1919). get_vat_declaration_totals, get_vat_ruta_source_lines
and api.reports.vat_declaration.fetch_invoice_deferral_shares read it.

The functions were SECURITY INVOKER: a signed-in user who is no member of the company reads nothing (the last condition of
`deferrals`, which every other part starts from), as under RLS."""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_SHARES = text("""
  -- Every part is of one interim class, 29xx (a förutbetald intäkt) or 17xx
  -- (an upplupen intäkt), taken of what the invoice booked on that class and
  -- read off that class's lines only: the 29xx reading stays exactly what it
  -- was, and a rättelse that changes one row of an invoice that both defers
  -- and accrues moves only that row's sale.
  WITH RECURSIVE deferrals AS MATERIALIZED (
    -- vat_invoice_deferral_schedules(p_company_id): every periodisering a
    -- customer invoice booked, both directions: a förutbetald intäkt on 29xx
    -- (months from the invoice on) and an upplupen intäkt on 17xx (months
    -- before the invoice month). A row whose invoice item is gone
    -- (invoice_item_id SET NULL) has no known moms-sats and keeps the old
    -- reading.
    SELECT s.id AS schedule_id,
           s.invoice_id,
           s.origin_journal_entry_id AS origin_entry_id,
           s.target_account,
           s.total_amount,
           COALESCE(i.vat_rate, 0) > 0 AS with_moms,
           left(s.balance_account, 2) AS interim_class
    FROM public.accrual_schedules s
    LEFT JOIN public.invoice_items i ON i.id = s.invoice_item_id
    WHERE s.company_id = CAST(:company_id AS uuid)
      AND s.direction = 'revenue'
      AND s.invoice_id IS NOT NULL
      AND s.origin_journal_entry_id IS NOT NULL
      AND s.balance_account ~ '^(17|29)[0-9]{2}$'
      AND (app.current_user_id() IS NULL OR public.caller_is_company_member(CAST(:company_id AS uuid)))
  ),
  -- What each invoice's verifikat booked on each interim class when it was
  -- posted, signed: its lines now, less what an inline rättelse added and
  -- plus what it struck (journal_entry_rattelse_log), so a rättelse moves the
  -- sale through its lines and never through the parts.
  booked AS (
    SELECT o.origin_entry_id,
           o.interim_class,
           COALESCE((
             SELECT sum(COALESCE(l.credit_amount, 0) - COALESCE(l.debit_amount, 0))
             FROM public.journal_entry_lines l
             WHERE l.journal_entry_id = o.origin_entry_id
               AND l.account_number ~ '^(17|29)[0-9]{2}$'
               AND left(l.account_number, 2) = o.interim_class
           ), 0)
           - COALESCE((
             SELECT sum(COALESCE((x ->> 'credit_amount')::numeric, 0) - COALESCE((x ->> 'debit_amount')::numeric, 0))
             FROM public.journal_entry_rattelse_log r
             CROSS JOIN LATERAL jsonb_array_elements(COALESCE(r.added_lines, '[]'::jsonb)) x
             WHERE r.journal_entry_id = o.origin_entry_id
               AND r.company_id = CAST(:company_id AS uuid)
               AND r.rattelse_type = 'lines'
               AND x ->> 'account_number' ~ '^(17|29)[0-9]{2}$'
               AND left(x ->> 'account_number', 2) = o.interim_class
           ), 0)
           + COALESCE((
             SELECT sum(COALESCE((x ->> 'credit_amount')::numeric, 0) - COALESCE((x ->> 'debit_amount')::numeric, 0))
             FROM public.journal_entry_rattelse_log r
             CROSS JOIN LATERAL jsonb_array_elements(COALESCE(r.struck_lines, '[]'::jsonb)) x
             WHERE r.journal_entry_id = o.origin_entry_id
               AND r.company_id = CAST(:company_id AS uuid)
               AND r.rattelse_type = 'lines'
               AND x ->> 'account_number' ~ '^(17|29)[0-9]{2}$'
               AND left(x ->> 'account_number', 2) = o.interim_class
           ), 0) AS amount
    FROM (SELECT DISTINCT d.origin_entry_id, d.interim_class FROM deferrals d) o
  ),
  -- Per invoice and interim class, each revenue account's part of every
  -- krona the invoice booked on that class: its periodiseringar with moms on
  -- that account, over all the invoice put on the class. All of it is what
  -- the verifikat booked, not the schedules: createSchedulesForCustomerInvoice
  -- goes on past a row it could not schedule, and such a row is not known to
  -- carry moms. A part without moms is not read, as before.
  invoice_shares AS (
    SELECT d.origin_entry_id,
           d.invoice_id,
           d.interim_class,
           d.target_account,
           sum(d.total_amount) FILTER (WHERE d.with_moms) / b.amount AS share
    FROM deferrals d
    JOIN booked b
      ON b.origin_entry_id = d.origin_entry_id
     AND b.interim_class = d.interim_class
    WHERE b.amount <> 0
    GROUP BY d.origin_entry_id, d.invoice_id, d.interim_class, d.target_account, b.amount
    HAVING bool_or(d.with_moms)
  ),
  -- The verifikat that book a periodisering with moms, each with the parts
  -- its interim lines are read at: the invoice's verifikat, and the
  -- kreditfaktura of the invoice (its rows carry the original's
  -- periodisering), at the invoice's parts; a month (Dr 29xx or 17xx / Cr its
  -- revenue account) whole, on its schedule's revenue account and class,
  -- once also when "Lös upp nu" links several months to one verifikat
  -- (commit_accrual_dissolution).
  -- A month holds nothing but its schedule's periodisering, so its part
  -- reads every interim line of it (whole): one a rättelse moved to the
  -- other class nets to nothing too.
  root_shares AS (
    SELECT s.origin_entry_id AS root_id, s.target_account, s.interim_class, s.share, false AS whole
    FROM invoice_shares s
    UNION ALL
    SELECT e.id, s.target_account, s.interim_class, s.share, false
    FROM invoice_shares s
    JOIN public.invoices cn
      ON cn.credited_invoice_id = s.invoice_id
     AND cn.company_id = CAST(:company_id AS uuid)
    JOIN public.journal_entries e
      ON e.source_type = 'credit_note'
     AND e.source_id = cn.id
     AND e.company_id = CAST(:company_id AS uuid)
    UNION ALL
    SELECT DISTINCT i.journal_entry_id, d.target_account, d.interim_class, 1::numeric, true
    FROM deferrals d
    JOIN public.accrual_schedule_installments i ON i.schedule_id = d.schedule_id
    WHERE d.with_moms
      AND i.journal_entry_id IS NOT NULL
  ),
  -- Every storno and rättelse down from them, each following its root.
  chain AS (
    SELECT DISTINCT r.root_id AS id, r.root_id FROM root_shares r
    UNION
    SELECT n.id, c.root_id
    FROM chain c
    CROSS JOIN LATERAL (
      SELECT x.id FROM public.journal_entries x
      WHERE x.reverses_id = c.id AND x.company_id = CAST(:company_id AS uuid)
      UNION ALL
      SELECT y.id FROM public.journal_entries y
      WHERE y.correction_of_id = c.id AND y.company_id = CAST(:company_id AS uuid)
    ) n
  ),
  -- What a verifikat of an invoice's own chain (the invoice's verifikat, a
  -- storno or rättelse of it) reads as the sale beyond what the invoice's
  -- schedules release, per interim class: what a rättelse added to its lines
  -- of the class over what the invoice booked on it, at the invoice's parts
  -- with moms.
  claimed AS (
    SELECT c.id,
           s.interim_class,
           sum(s.share) * (
             COALESCE((
               SELECT sum(COALESCE(l.credit_amount, 0) - COALESCE(l.debit_amount, 0))
               FROM public.journal_entry_lines l
               WHERE l.journal_entry_id = c.id
                 AND l.account_number ~ '^(17|29)[0-9]{2}$'
                 AND left(l.account_number, 2) = s.interim_class
             ), 0) - b.amount
           ) AS amount
    FROM chain c
    JOIN invoice_shares s ON s.origin_entry_id = c.root_id
    JOIN booked b
      ON b.origin_entry_id = c.root_id
     AND b.interim_class = s.interim_class
    GROUP BY c.id, s.interim_class, b.amount
  ),
  -- A manual periodisering spread out of such a verifikat, on the same
  -- interim class, releases what that verifikat already reads as the sale,
  -- up to that part: so much of each of its months nets to nothing, like a
  -- release, and the sale is counted once. The rest keeps the reading a
  -- manual periodisering has. The months of an undone plan are all stornoed,
  -- so each nets to nothing whole.
  manual_plans AS (
    SELECT m.id, m.origin_journal_entry_id, m.target_account, m.total_amount, m.status,
           left(m.balance_account, 2) AS interim_class
    FROM public.accrual_schedules m
    WHERE m.company_id = CAST(:company_id AS uuid)
      AND m.source_kind = 'manual'
      AND m.direction = 'revenue'
      AND m.balance_account ~ '^(17|29)[0-9]{2}$'
      AND EXISTS (
        SELECT 1 FROM claimed x
        WHERE x.id = m.origin_journal_entry_id
          AND x.interim_class = left(m.balance_account, 2)
          AND x.amount > 0
      )
  ),
  manual_roots AS (
    SELECT DISTINCT i.journal_entry_id AS root_id,
           p.target_account,
           p.interim_class,
           CASE WHEN p.status = 'cancelled' THEN 1::numeric
                ELSE LEAST(1::numeric, x.amount / t.total) END AS share,
           true AS whole
    FROM manual_plans p
    JOIN claimed x
      ON x.id = p.origin_journal_entry_id
     AND x.interim_class = p.interim_class
    LEFT JOIN (
      SELECT q.origin_journal_entry_id, q.interim_class, sum(q.total_amount) AS total
      FROM manual_plans q
      WHERE q.status <> 'cancelled'
      GROUP BY q.origin_journal_entry_id, q.interim_class
    ) t
      ON t.origin_journal_entry_id = p.origin_journal_entry_id
     AND t.interim_class = p.interim_class
    JOIN public.accrual_schedule_installments i ON i.schedule_id = p.id
    WHERE i.journal_entry_id IS NOT NULL
      AND (p.status = 'cancelled' OR t.total > 0)
  ),
  manual_chain AS (
    SELECT DISTINCT r.root_id AS id, r.root_id FROM manual_roots r
    UNION
    SELECT n.id, c.root_id
    FROM manual_chain c
    CROSS JOIN LATERAL (
      SELECT x.id FROM public.journal_entries x
      WHERE x.reverses_id = c.id AND x.company_id = CAST(:company_id AS uuid)
      UNION ALL
      SELECT y.id FROM public.journal_entries y
      WHERE y.correction_of_id = c.id AND y.company_id = CAST(:company_id AS uuid)
    ) n
  )
  -- One row per verifikat and revenue account: share is the part of its
  -- 29xx lines, accrued_share the part of its 17xx lines (a month's part is
  -- both). Each part to 12 decimals, which a double carries exactly, so a
  -- fold in TS (multiplyOre) rounds every line as round(amount * share, 2)
  -- does here.
  SELECT r.id AS journal_entry_id,
         r.target_account,
         round(COALESCE(sum(r.share) FILTER (WHERE r.interim_class = '29' OR r.whole), 0), 12) AS share,
         round(COALESCE(sum(r.share) FILTER (WHERE r.interim_class = '17' OR r.whole), 0), 12) AS accrued_share
  FROM (
    SELECT c.id, s.target_account, s.interim_class, s.share, s.whole
    FROM chain c
    JOIN root_shares s ON s.root_id = c.root_id
    UNION ALL
    SELECT c.id, s.target_account, s.interim_class, s.share, s.whole
    FROM manual_chain c
    JOIN manual_roots s ON s.root_id = c.root_id
  ) r
  GROUP BY r.id, r.target_account
""")


async def vat_invoice_deferral_shares(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(_SHARES, {"company_id": company_id})
  return [dict(row) for row in rows.mappings()]
