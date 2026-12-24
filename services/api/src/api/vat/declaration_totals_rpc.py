"""get_vat_declaration_totals and get_vat_ruta_source_lines (db_objects: vat, python_service) with their helper
vat_declaration_special_entries: the momsdeklaration figure read off the ledger, and the lines behind a ruta. Accounted's
SQL functions as one statement each, so every section of an answer reads the same snapshot.

Two helpers belong to other modules and are read first: skattekonto_shape_accounts (tax) and vat_invoice_deferral_shares
(invoicing). ledger_account_days_ready is inlined, as in every port that reads the day summaries. The functions were
SECURITY INVOKER: a signed-in user who is no member of the company reads nothing (the `company` CTE), as under RLS."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import ARRAY, Date, Integer, Numeric, Text, Uuid, bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

_COMPANY = """
  company AS MATERIALIZED (
    SELECT CAST(:company_id AS uuid) AS id
    WHERE app.current_user_id() IS NULL OR public.caller_is_company_member(CAST(:company_id AS uuid))
  ),
  -- ledger_account_days_ready(p_company_id): the day summaries are built for the company.
  ready AS MATERIALIZED (
    SELECT EXISTS (
      SELECT 1 FROM public.ledger_account_days_companies r WHERE r.company_id = (SELECT id FROM company)
    ) AS indexed
  ),
  closing_entries AS (
    SELECT fp.closing_entry_id AS id
    FROM public.fiscal_periods fp
    WHERE fp.company_id = (SELECT id FROM company)
      AND fp.closing_entry_id IS NOT NULL
  )
"""

# vat_declaration_special_entries(...) after _COMPANY: `special(id, reason)`. Its p_net_shape_* lists are :shape_ruta and
# :shape_net, p_ruta_accounts and p_net_accounts are :ruta and :net, and :tax is skattekonto_shape_accounts (1630, plus
# 2012 for an enskild firma).
_SPECIAL_ENTRIES = """
  -- Shape 1 needs a line on one of its net accounts, shape 2 one on the skattekonto: no other verifikat can be a
  -- momsredovisning.
  shape_line_accounts AS MATERIALIZED (
    SELECT unnest(:shape_net) AS account_number
    UNION
    SELECT unnest(:tax)
  ),
  -- The days such a line can be on: once the company is built, the days on which those accounts moved; until then every
  -- day of the period.
  shape_days AS MATERIALIZED (
    SELECT DISTINCT d.entry_date AS day
    FROM public.ledger_account_days d
    WHERE (SELECT indexed FROM ready)
      AND d.company_id = (SELECT id FROM company)
      AND d.entry_date >= :start
      AND d.entry_date <= :end
      AND d.account_number = ANY (ARRAY(SELECT account_number FROM shape_line_accounts))
      AND d.line_count > 0
    UNION ALL
    SELECT g::date
    FROM generate_series(CAST(:start AS timestamp), CAST(:end AS timestamp), interval '1 day') g
    WHERE NOT (SELECT indexed FROM ready)
  ),
  -- Every opening balance of the company with the stornos and rättelser of it, down the chain, each with the IB at its
  -- root. Not dated by the period on purpose: a storno can be dated apart from its IB. An opening balance is always its
  -- own root. Only a balance is an IB: an entry tagged opening_balance that books a resultatkonto (class 3-8, which no
  -- IB door writes: a verifikat marked as IB in bank reconciliation) is an ordinary verifikat here.
  ib_chain AS (
    WITH RECURSIVE chain AS (
      SELECT o.id, o.id AS root_id
      FROM public.journal_entries o
      WHERE o.company_id = (SELECT id FROM company)
        AND o.source_type = 'opening_balance'
        AND NOT EXISTS (
          SELECT 1 FROM public.journal_entry_lines r
          WHERE r.journal_entry_id = o.id
            AND substr(r.account_number, 1, 1) IN ('3', '4', '5', '6', '7', '8')
        )
      UNION
      SELECT n.id, c.root_id
      FROM chain c
      CROSS JOIN LATERAL (
        SELECT x.id FROM public.journal_entries x
        WHERE x.reverses_id = c.id AND x.company_id = (SELECT id FROM company)
          AND x.source_type IS DISTINCT FROM 'opening_balance'
        UNION ALL
        SELECT y.id FROM public.journal_entries y
        WHERE y.correction_of_id = c.id AND y.company_id = (SELECT id FROM company)
          AND y.source_type IS DISTINCT FROM 'opening_balance'
      ) n
    )
    SELECT chain.id, chain.root_id FROM chain
  ),
  -- Whether an opening balance feeds this declaration. It does only when it is dated after the period's first day AND the
  -- books hold no other verifikat of the period before it: then it is the only carrier of those days' VAT (a migration
  -- mid-period). An IB on the first day carries only earlier periods; one after the first day with the period's earlier
  -- days in the books (the year-end roll-forward into a räkenskapsår starting mid-period, an import that brought the
  -- earlier verifikat) would count them twice.
  ib_roots AS (
    SELECT o.id,
           o.entry_date > :start
           AND o.entry_date <= :end
           AND NOT EXISTS (
             SELECT 1 FROM public.journal_entries v
             WHERE v.company_id = (SELECT id FROM company)
               AND v.status IN ('posted', 'reversed')
               AND v.entry_date >= :start
               AND v.entry_date < o.entry_date
               AND NOT EXISTS (SELECT 1 FROM ib_chain b WHERE b.id = v.id)
           ) AS counts
    FROM public.journal_entries o
    WHERE o.id IN (SELECT ib_chain.root_id FROM ib_chain)
  ),
  -- Each chain member follows the IB at its root (if two roots ever meet, it counts only when both do).
  ib_members AS (
    SELECT b.id, bool_and(r.counts) AS counts
    FROM ib_chain b
    JOIN ib_roots r ON r.id = b.root_id
    GROUP BY b.id
  ),
  cutoff_reversals AS (
    SELECT DISTINCT k.journal_entry_id AS id
    FROM public.kontantmetod_cutoff_entries k
    WHERE k.kind IN ('receivable_reversal', 'payable_reversal')
      AND k.journal_entry_id IS NOT NULL
  ),
  -- The verifikat a person marked as no momsredovisning: the latest mark on a verifikat decides, a withdrawn one restores
  -- the shapes.
  marked_roots AS (
    SELECT latest.id
    FROM (
      SELECT DISTINCT ON (k.journal_entry_id) k.journal_entry_id AS id, k.action
      FROM public.vat_momsredovisning_marks k
      WHERE k.company_id = (SELECT id FROM company)
      ORDER BY k.journal_entry_id, k.created_at DESC, k.id DESC
    ) latest
    WHERE latest.action = 'not_momsredovisning'
  ),
  -- A storno annuls its original line for line, so it follows the original's mark: otherwise the storno alone would pass
  -- for a momsredovisning while the annulled original still counts.
  marked AS (
    SELECT r.id FROM marked_roots r
    UNION
    SELECT s.id
    FROM public.journal_entries s
    JOIN marked_roots r ON r.id = s.reverses_id
    WHERE s.company_id = (SELECT id FROM company)
  ),
  -- The verifikat of the period the rutor read (not tagged, not a cut-off reversal, no chain member: neither shape applies
  -- to a chain member, not marked as no momsredovisning) with a line on a shape's own account.
  shape_candidates AS MATERIALIZED (
    SELECT e.id
    FROM public.journal_entries e
    WHERE e.company_id = (SELECT id FROM company)
      AND e.status IN ('posted', 'reversed')
      AND e.entry_date = ANY (ARRAY(SELECT day FROM shape_days))
      AND e.entry_date >= :start
      AND e.entry_date <= :end
      AND NOT (
        e.status = 'posted'
        AND EXISTS (SELECT 1 FROM closing_entries c WHERE c.id = e.id)
      )
      AND e.source_type IS DISTINCT FROM 'vat_settlement'
      AND NOT EXISTS (SELECT 1 FROM cutoff_reversals k WHERE k.id = e.id)
      AND NOT EXISTS (SELECT 1 FROM ib_members m WHERE m.id = e.id)
      AND NOT EXISTS (SELECT 1 FROM marked k WHERE k.id = e.id)
      AND EXISTS (
        SELECT 1 FROM public.journal_entry_lines l
        WHERE l.journal_entry_id = e.id
          AND l.account_number = ANY (ARRAY(SELECT account_number FROM shape_line_accounts))
      )
  ),
  -- Both momsredovisning shapes, from every line of each candidate:
  --   net_shape (shape 1): a declaration account AND a 2650/1650 line, unless no declaration-account line stands against a
  --     2650/1650 line (one in debit, the other in credit) and one of the declaration lines is a sales or purchase base (a
  --     declaration account outside 26xx): then it is a sale or a purchase with a 2650/1650 line next to it, and the rutor
  --     read it. The side of a line is the sign of debit minus credit; a zero line has none.
  --   tax_shape (shape 2): a pure movement between VAT accounts and the skattekonto: a 26xx declaration line, a skattekonto
  --     line, no 2650/1650 line, and NOTHING else but 26xx, the skattekonto and 3740 (öres- och kronutjämning) on any line.
  shape_flags AS (
    SELECT f.id,
           f.ruta_line AND f.net_line
             AND ((f.ruta_debit AND f.net_credit) OR (f.ruta_credit AND f.net_debit) OR NOT f.base_line) AS net_shape,
           f.moms_ruta_line AND f.tax_line AND NOT f.any_net_line AND NOT f.other_line AS tax_shape
    FROM (
      SELECT l.journal_entry_id AS id,
             COALESCE(bool_or(l.account_number = ANY (:shape_ruta)), false) AS ruta_line,
             COALESCE(bool_or(l.account_number = ANY (:shape_net)), false) AS net_line,
             COALESCE(bool_or(l.account_number = ANY (:shape_ruta)
                              AND COALESCE(l.debit_amount, 0) > COALESCE(l.credit_amount, 0)), false) AS ruta_debit,
             COALESCE(bool_or(l.account_number = ANY (:shape_ruta)
                              AND COALESCE(l.debit_amount, 0) < COALESCE(l.credit_amount, 0)), false) AS ruta_credit,
             COALESCE(bool_or(l.account_number = ANY (:shape_net)
                              AND COALESCE(l.debit_amount, 0) > COALESCE(l.credit_amount, 0)), false) AS net_debit,
             COALESCE(bool_or(l.account_number = ANY (:shape_net)
                              AND COALESCE(l.debit_amount, 0) < COALESCE(l.credit_amount, 0)), false) AS net_credit,
             COALESCE(bool_or(l.account_number = ANY (:shape_ruta)
                              AND l.account_number NOT LIKE '26%'
                              AND COALESCE(l.debit_amount, 0) <> COALESCE(l.credit_amount, 0)), false) AS base_line,
             COALESCE(bool_or(l.account_number = ANY (:ruta)
                              AND l.account_number LIKE '26%'), false) AS moms_ruta_line,
             COALESCE(bool_or(l.account_number = ANY (:tax)), false) AS tax_line,
             COALESCE(bool_or(l.account_number = ANY (:net)), false) AS any_net_line,
             COALESCE(bool_or(l.account_number NOT LIKE '26%'
                              AND l.account_number <> ALL (:tax)
                              AND l.account_number <> '3740'), false) AS other_line
      FROM shape_candidates c
      JOIN public.journal_entry_lines l ON l.journal_entry_id = c.id
      GROUP BY l.journal_entry_id
    ) f
  ),
  special AS MATERIALIZED (
    SELECT m.id,
           CASE WHEN m.counts THEN 'counted_opening_balance' ELSE 'carried_opening_balance' END AS reason
    FROM ib_members m
    UNION ALL
    SELECT k.id, 'kontantmetod_cutoff'
    FROM cutoff_reversals k
    UNION ALL
    SELECT f.id, 'momsredovisning_shape'
    FROM shape_flags f
    WHERE f.net_shape OR f.tax_shape
  )
"""

_TOTALS = text(f"""
  WITH {_COMPANY},
  {_SPECIAL_ENTRIES},
  -- Cut-off reversals and carried chain members, of any period.
  left_out AS (
    SELECT s.id FROM special s WHERE s.reason IN ('kontantmetod_cutoff', 'carried_opening_balance')
  ),
  shaped AS (
    SELECT s.id FROM special s WHERE s.reason = 'momsredovisning_shape'
  ),
  -- The period's verifikat: the counts per source_type and the ones the rutor leave out before any shape (tagged, cut-off
  -- reversal, carried opening balance). The posted bokslut is no verifikat here.
  period_entries AS (
    SELECT e.source_type,
           count(*)::int AS n,
           array_agg(e.id) FILTER (
             WHERE e.source_type = 'vat_settlement'
                OR e.id IN (SELECT x.id FROM left_out x)
           ) AS left_out
    FROM public.journal_entries e
    WHERE e.company_id = (SELECT id FROM company)
      AND e.status IN ('posted', 'reversed')
      AND e.entry_date >= :start
      AND e.entry_date <= :end
      AND NOT (
        e.status = 'posted'
        AND e.id IN (SELECT c.id FROM closing_entries c)
      )
    GROUP BY e.source_type
  ),
  -- The account lists as a lookup table, built once (crm#1331).
  measured_accounts AS MATERIALIZED (
    SELECT DISTINCT unnest(:accounts) AS account_number
  ),
  -- Every verifikat of the period the rutor do not read: left out, shaped, or the posted bokslut
  -- (fiscal_periods.closing_entry_id).
  not_read AS MATERIALIZED (
    SELECT unnest(g.left_out) AS id FROM period_entries g
    UNION
    SELECT s.id FROM shaped s
    UNION
    SELECT e.id
    FROM public.journal_entries e
    WHERE e.id IN (SELECT c.id FROM closing_entries c)
      AND e.company_id = (SELECT id FROM company)
      AND e.status = 'posted'
      AND e.entry_date >= :start
      AND e.entry_date <= :end
  ),
  -- Built: the stored days less what the rutor do not read. An account appears exactly when at least one line the rutor
  -- read is on it.
  day_sums AS (
    SELECT d.account_number,
           sum(d.debit) AS debit,
           sum(d.credit) AS credit,
           sum(d.line_count) AS line_count
    FROM public.ledger_account_days d
    JOIN measured_accounts a ON a.account_number = d.account_number
    WHERE (SELECT indexed FROM ready)
      AND d.company_id = (SELECT id FROM company)
      AND d.entry_date >= :start
      AND d.entry_date <= :end
    GROUP BY d.account_number
  ),
  not_read_sums AS (
    SELECT l.account_number,
           sum(COALESCE(l.debit_amount, 0)) AS debit,
           sum(COALESCE(l.credit_amount, 0)) AS credit,
           count(*) AS line_count
    FROM not_read x
    JOIN public.journal_entry_lines l ON l.journal_entry_id = x.id
    JOIN measured_accounts a ON a.account_number = l.account_number
    WHERE (SELECT indexed FROM ready)
    GROUP BY l.account_number
  ),
  ledger_totals AS (
    SELECT d.account_number,
           d.debit - COALESCE(x.debit, 0) AS debit,
           d.credit - COALESCE(x.credit, 0) AS credit
    FROM day_sums d
    LEFT JOIN not_read_sums x ON x.account_number = d.account_number
    WHERE d.line_count - COALESCE(x.line_count, 0) > 0
    UNION ALL
    -- Not built yet: the lines the rutor read. not_read holds the posted bokslut.
    SELECT l.account_number,
           sum(l.debit_amount) AS debit,
           sum(l.credit_amount) AS credit
    FROM public.journal_entries e
    JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
    JOIN measured_accounts a ON a.account_number = l.account_number
    WHERE NOT (SELECT indexed FROM ready)
      AND e.company_id = (SELECT id FROM company)
      AND e.status IN ('posted', 'reversed')
      AND e.entry_date >= :start
      AND e.entry_date <= :end
      AND NOT EXISTS (SELECT 1 FROM not_read x WHERE x.id = e.id)
    GROUP BY l.account_number
  ),
  -- A periodisering an invoice booked with moms (crm#1919), a förutbetald intäkt on 29xx or an upplupen intäkt on 17xx, is
  -- read as the sale it defers or accrues, on the date of the verifikat that books it: every interim line of the invoice's
  -- verifikat, its kreditfaktura and its months, and of every storno and rättelse down from them, counts on the revenue
  -- account at the part of the line's interim class (vat_invoice_deferral_shares: share for 29xx, accrued_share for 17xx),
  -- with its own sign. The invoice's line counts in the invoice's period; a month, Dr 29xx or 17xx / Cr the revenue
  -- account, nets to nothing. Each line's part is rounded to öre before it is summed, as the drill-down lists it.
  deferral_totals AS (
    SELECT d.target_account AS account_number,
           sum(round(COALESCE(l.debit_amount, 0) * p.part, 2)) AS debit,
           sum(round(COALESCE(l.credit_amount, 0) * p.part, 2)) AS credit
    FROM unnest(:deferral_entries, :deferral_targets, :deferral_shares, :deferral_accrued_shares)
      AS d(journal_entry_id, target_account, share, accrued_share)
    JOIN measured_accounts a ON a.account_number = d.target_account
    JOIN public.journal_entries e ON e.id = d.journal_entry_id
    JOIN public.journal_entry_lines l
      ON l.journal_entry_id = e.id
     AND l.account_number ~ '^(17|29)[0-9]{{2}}$'
    -- A 17xx line takes the 17xx part, a 29xx line the 29xx part.
    CROSS JOIN LATERAL (
      SELECT CASE WHEN left(l.account_number, 2) = '17' THEN d.accrued_share ELSE d.share END AS part
    ) p
    WHERE e.company_id = (SELECT id FROM company)
      AND e.status IN ('posted', 'reversed')
      AND e.entry_date >= :start
      AND e.entry_date <= :end
      AND NOT EXISTS (SELECT 1 FROM not_read x WHERE x.id = e.id)
    GROUP BY d.target_account
  ),
  totals AS (
    SELECT t.account_number, sum(t.debit) AS debit, sum(t.credit) AS credit
    FROM (
      SELECT * FROM ledger_totals
      UNION ALL
      SELECT * FROM deferral_totals
    ) t
    GROUP BY t.account_number
  )
  SELECT
    -- The amounts as text: a jsonb number would reach Python as a float.
    COALESCE((
      SELECT jsonb_agg(jsonb_build_object(
        'account_number', t.account_number,
        'debit', t.debit::text,
        'credit', t.credit::text
      ) ORDER BY t.account_number)
      FROM totals t
    ), '[]'::jsonb) AS totals,
    COALESCE((
      SELECT jsonb_agg(jsonb_build_object(
        'id', e.id,
        'status', e.status,
        'entry_date', e.entry_date,
        'source_type', e.source_type,
        'voucher_series', e.voucher_series,
        'voucher_number', e.voucher_number
      ) ORDER BY e.entry_date, e.id)
      FROM public.journal_entries e
      WHERE e.id IN (SELECT s.id FROM shaped s)
    ), '[]'::jsonb) AS settlement_shaped_entries,
    COALESCE((
      SELECT jsonb_object_agg(COALESCE(g.source_type, ''), g.n) FROM period_entries g
    ), '{{}}'::jsonb) AS source_type_counts,
    -- The opening balances this declaration counts, so the momsredovisning matcher (carriedIntoPeriod) reads the same
    -- decision: dated in the period, counted, and not a cut-off reversal.
    COALESCE((
      SELECT jsonb_agg(jsonb_build_object(
        'id', e.id,
        'status', e.status,
        'entry_date', e.entry_date
      ) ORDER BY e.entry_date, e.id)
      FROM public.journal_entries e
      WHERE e.id IN (SELECT s.id FROM special s WHERE s.reason = 'counted_opening_balance')
        AND NOT EXISTS (SELECT 1 FROM left_out x WHERE x.id = e.id)
        AND e.source_type = 'opening_balance'
        AND e.company_id = (SELECT id FROM company)
        AND e.status IN ('posted', 'reversed')
        AND e.entry_date >= :start
        AND e.entry_date <= :end
        AND NOT (
          e.status = 'posted'
          AND EXISTS (SELECT 1 FROM closing_entries c WHERE c.id = e.id)
        )
    ), '[]'::jsonb) AS counted_opening_balances
""").bindparams(
  bindparam("start", type_=Date()),
  bindparam("end", type_=Date()),
  *(bindparam(name, type_=ARRAY(Text())) for name in ("accounts", "ruta", "net", "shape_ruta", "shape_net", "tax", "deferral_targets")),
  bindparam("deferral_entries", type_=ARRAY(Uuid())),
  bindparam("deferral_shares", type_=ARRAY(Numeric())),
  bindparam("deferral_accrued_shares", type_=ARRAY(Numeric())),
)


_SPECIAL = text(f"""
  WITH {_COMPANY},
  {_SPECIAL_ENTRIES}
  SELECT id AS journal_entry_id, reason FROM special
""").bindparams(
  bindparam("start", type_=Date()),
  bindparam("end", type_=Date()),
  *(bindparam(name, type_=ARRAY(Text())) for name in ("ruta", "net", "shape_ruta", "shape_net", "tax")),
)


async def vat_declaration_special_entries(
  session: AsyncSession, company_id: UUID, start: date, end: date, ruta_accounts: list[str], net_accounts: list[str]
) -> list[dict[str, Any]]:
  """vat_declaration_special_entries(...) with p_net_shape_* the same lists as p_ruta_accounts and p_net_accounts, as every
  TS caller passes them: `{journal_entry_id, reason}` of each verifikat the rutor treat apart (carried_opening_balance and
  kontantmetod_cutoff of any period and momsredovisning_shape in this one are left out; counted_opening_balance is read)."""
  from api.tax.service import skattekonto_shape_accounts

  rows = await session.execute(
    _SPECIAL,
    {
      "company_id": company_id,
      "start": start,
      "end": end,
      "ruta": ruta_accounts,
      "net": net_accounts,
      "shape_ruta": ruta_accounts,
      "shape_net": net_accounts,
      "tax": await skattekonto_shape_accounts(session, company_id),
    },
  )
  return [{"journal_entry_id": str(row.journal_entry_id), "reason": row.reason} for row in rows]


def _decimal(value: str | None) -> Decimal | None:
  return None if value is None else Decimal(value)


async def get_vat_declaration_totals(
  session: AsyncSession,
  company_id: UUID,
  start: date,
  end: date,
  accounts: list[str],
  ruta_accounts: list[str],
  net_accounts: list[str],
) -> dict[str, Any]:
  """The momsdeklaration figure of a period, as the RPC's jsonb: `totals` ({account_number, debit, credit} in Decimal,
  per account of `accounts` in account order), `settlement_shaped_entries` (the untagged verifikat left out because they
  look like a momsredovisning), `source_type_counts` (every posted or reversed verifikat of the period) and
  `counted_opening_balances`. Ids and dates are strings."""
  from api.invoices.service import vat_invoice_deferral_shares
  from api.tax.service import skattekonto_shape_accounts

  measured = set(accounts)
  shares = await vat_invoice_deferral_shares(session, company_id)
  row = (
    await session.execute(
      _TOTALS,
      {
        "company_id": company_id,
        "start": start,
        "end": end,
        "accounts": accounts,
        "ruta": ruta_accounts,
        "net": net_accounts,
        # Shape 1 of the figure reads only the accounts it measures.
        "shape_ruta": [a for a in ruta_accounts if a in measured],
        "shape_net": [a for a in net_accounts if a in measured],
        "tax": await skattekonto_shape_accounts(session, company_id),
        "deferral_entries": [s["journal_entry_id"] for s in shares],
        "deferral_targets": [s["target_account"] for s in shares],
        "deferral_shares": [s["share"] for s in shares],
        "deferral_accrued_shares": [s["accrued_share"] for s in shares],
      },
    )
  ).one()
  return {
    "totals": [{**t, "debit": _decimal(t["debit"]), "credit": _decimal(t["credit"])} for t in row.totals],
    "settlement_shaped_entries": row.settlement_shaped_entries,
    "source_type_counts": row.source_type_counts,
    "counted_opening_balances": row.counted_opening_balances,
  }


_RUTA_SOURCE_LINES = text(f"""
  WITH {_COMPANY},
  {_SPECIAL_ENTRIES},
  -- The days a line on the ruta's accounts can be on: once the company is built, the days on which they moved; until then
  -- every day of the period.
  ruta_days AS MATERIALIZED (
    SELECT DISTINCT d.entry_date AS day
    FROM public.ledger_account_days d
    WHERE (SELECT indexed FROM ready)
      AND d.company_id = (SELECT id FROM company)
      AND d.entry_date >= :start
      AND d.entry_date <= :end
      AND d.account_number = ANY (:accounts)
      AND d.line_count > 0
    UNION ALL
    SELECT g::date
    FROM generate_series(CAST(:start AS timestamp), CAST(:end AS timestamp), interval '1 day') g
    WHERE NOT (SELECT indexed FROM ready)
  ),
  -- The ruta's lines: those on its accounts, and the interim lines (17xx and 29xx) read as a sale on one of them
  -- (vat_invoice_deferral_shares, crm#1919), each at the parts of its interim class the figure sums, every part rounded to
  -- öre as the figure rounds it.
  read_lines AS (
    SELECT l.id AS line_id, je.id AS entry_id, je.voucher_number AS voucher, je.voucher_series AS series,
           je.entry_date AS day, je.description AS text, je.status AS entry_status, je.source_type AS entry_source,
           l.debit_amount AS debit, l.credit_amount AS credit
    FROM public.journal_entries je
    JOIN public.journal_entry_lines l ON l.journal_entry_id = je.id
    WHERE je.company_id = (SELECT id FROM company)
      AND je.entry_date = ANY (ARRAY(SELECT day FROM ruta_days))
      AND l.account_number = ANY (:accounts)
    UNION ALL
    SELECT d.line_id, je.id, je.voucher_number, je.voucher_series, je.entry_date, je.description,
           je.status, je.source_type, d.debit, d.credit
    FROM (
      SELECT ds.journal_entry_id,
             dl.id AS line_id,
             sum(round(COALESCE(dl.debit_amount, 0) * dp.part, 2)) AS debit,
             sum(round(COALESCE(dl.credit_amount, 0) * dp.part, 2)) AS credit
      FROM unnest(:deferral_entries, :deferral_targets, :deferral_shares, :deferral_accrued_shares)
        AS ds(journal_entry_id, target_account, share, accrued_share)
      -- The period first, so only its verifikat's lines are read and grouped.
      JOIN public.journal_entries dj
        ON dj.id = ds.journal_entry_id
       AND dj.company_id = (SELECT id FROM company)
       AND dj.entry_date >= :start
       AND dj.entry_date <= :end
      JOIN public.journal_entry_lines dl
        ON dl.journal_entry_id = ds.journal_entry_id
       AND dl.account_number ~ '^(17|29)[0-9]{{2}}$'
      -- A 17xx line takes the 17xx part, a 29xx line the 29xx part; a line with no part on the ruta's accounts is not
      -- listed.
      CROSS JOIN LATERAL (
        SELECT CASE WHEN left(dl.account_number, 2) = '17' THEN ds.accrued_share ELSE ds.share END AS part
      ) dp
      WHERE ds.target_account = ANY (:accounts)
        AND dp.part <> 0
      GROUP BY ds.journal_entry_id, dl.id
    ) d
    JOIN public.journal_entries je ON je.id = d.journal_entry_id
    WHERE je.company_id = (SELECT id FROM company)
  )
  SELECT r.line_id,
         r.entry_id AS journal_entry_id,
         r.voucher AS voucher_number,
         COALESCE(r.series, 'A') AS voucher_series,
         r.day AS entry_date,
         COALESCE(r.text, '') AS description,
         r.debit AS debit_amount,
         r.credit AS credit_amount
  FROM read_lines r
  WHERE r.entry_status IN ('posted', 'reversed')
    AND r.day >= :start
    AND r.day <= :end
    AND NOT (
      r.entry_status = 'posted'
      AND EXISTS (SELECT 1 FROM closing_entries c WHERE c.id = r.entry_id)
    )
    AND r.entry_source IS DISTINCT FROM 'vat_settlement'
    -- Left out (cut-off reversal, carried opening balance) or shaped; a counted chain member stays.
    AND NOT EXISTS (
      SELECT 1 FROM special x
      WHERE x.id = r.entry_id
        AND x.reason <> 'counted_opening_balance'
    )
    AND (
      :cursor_date IS NULL
      OR (r.day, r.voucher, r.entry_id, r.line_id) > (
        :cursor_date,
        :cursor_voucher_number,
        COALESCE(:cursor_entry_id, 'ffffffff-ffff-ffff-ffff-ffffffffffff'::uuid),
        COALESCE(:cursor_line_id, 'ffffffff-ffff-ffff-ffff-ffffffffffff'::uuid)
      )
    )
  ORDER BY r.day, r.voucher, r.entry_id, r.line_id
  LIMIT LEAST(GREATEST(COALESCE(:limit, 501), 1), 501)
""").bindparams(
  bindparam("start", type_=Date()),
  bindparam("end", type_=Date()),
  *(bindparam(name, type_=ARRAY(Text())) for name in ("accounts", "ruta", "net", "shape_ruta", "shape_net", "tax", "deferral_targets")),
  bindparam("deferral_entries", type_=ARRAY(Uuid())),
  bindparam("deferral_shares", type_=ARRAY(Numeric())),
  bindparam("deferral_accrued_shares", type_=ARRAY(Numeric())),
  bindparam("cursor_date", type_=Date()),
  bindparam("cursor_voucher_number", type_=Integer()),
  bindparam("cursor_entry_id", type_=Uuid()),
  bindparam("cursor_line_id", type_=Uuid()),
  bindparam("limit", type_=Integer()),
)


async def get_vat_ruta_source_lines(
  session: AsyncSession,
  company_id: UUID,
  start: date,
  end: date,
  accounts: list[str],
  ruta_accounts: list[str],
  net_accounts: list[str],
  cursor_date: date | None = None,
  cursor_voucher_number: int | None = None,
  cursor_entry_id: UUID | None = None,
  cursor_line_id: UUID | None = None,
  limit: int | None = 501,
) -> list[dict[str, Any]]:
  """The momsdeklaration ruta drill-down: exactly the lines get_vat_declaration_totals sums on `accounts`, in
  (entry_date, voucher_number, journal_entry_id, line_id) order, which is also the keyset cursor: pass the last row's four
  values for the next page. Each row has line_id, journal_entry_id, voucher_number, voucher_series, entry_date,
  description, debit_amount and credit_amount as the database types them (UUID, date, Decimal). At most 501 rows."""
  from api.invoices.service import vat_invoice_deferral_shares
  from api.tax.service import skattekonto_shape_accounts

  shares = await vat_invoice_deferral_shares(session, company_id)
  rows = await session.execute(
    _RUTA_SOURCE_LINES,
    {
      "company_id": company_id,
      "start": start,
      "end": end,
      "accounts": accounts,
      "ruta": ruta_accounts,
      "net": net_accounts,
      # Both shapes on the drill-down's own lists.
      "shape_ruta": ruta_accounts,
      "shape_net": net_accounts,
      "tax": await skattekonto_shape_accounts(session, company_id),
      "deferral_entries": [s["journal_entry_id"] for s in shares],
      "deferral_targets": [s["target_account"] for s in shares],
      "deferral_shares": [s["share"] for s in shares],
      "deferral_accrued_shares": [s["accrued_share"] for s in shares],
      "cursor_date": cursor_date,
      "cursor_voucher_number": cursor_voucher_number,
      "cursor_entry_id": cursor_entry_id,
      "cursor_line_id": cursor_line_id,
      "limit": limit,
    },
  )
  return [dict(row) for row in rows.mappings()]
