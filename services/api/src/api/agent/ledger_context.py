"""The ledger analysis behind the agent's context and "Vad din agent vet": the Python ports of the get_ledger_usage_stats and
get_ledger_deep_context RPCs (db_objects: reports, python_service; called by src/lib/agent-context/ledger-context.ts and
src/lib/agent-context/ledger-deep.ts).

The statements are the RPCs' own, as are the helpers they called: normalize_counterparty_key (kept in SQL),
grant_names_counterparty and imported_voucher_counterparty (here as SQL expressions). The RPCs ran as the caller under RLS
(SECURITY INVOKER): a signed-in non-member reads empty sections.
"""

import json
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import TextClause, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db_error import db_error
from api.transactions.booking_precedent import names_counterparty_sql

_WRAPPERS = "levfakt|levbet|levkreditfakt|kundfaktura|kundbet|kreditfaktura|avtalsfaktura"
_WRAPPERS_TO = "leverantörsfaktura från|betalning till|kundfaktura till|inbetalning från"


def imported_voucher_counterparty_sql(expression: str) -> str:
  """imported_voucher_counterparty(expression) as SQL: the counterparty in an imported verifikat's text, out of the wrapper the
  previous system wrote around it; the text itself when there is no wrapper, NULL when a wrapper names no one."""
  return rf"""coalesce(
    (regexp_match({expression}, '^\s*(?\:{_WRAPPERS})\s+(.*\S)\s*\(\d+\)\s*$', 'i'))[1],
    (regexp_match({expression}, '^\s*(?\:{_WRAPPERS_TO})\s+\d[0-9-]*\s+([^,]*[^,\s])\s*,[^,]*$', 'i'))[1],
    (regexp_match({expression}, '^\s*(?\:faktura|kreditfaktura)\s+\d+\s+(.*\S)\s*$', 'i'))[1],
    nullif(split_part((regexp_match({expression}, '^\s*leverantörsfaktura:\s*(.*\S)\s*$', 'i'))[1], ' - ', 1), ''),
    CASE
      WHEN {expression} ~* '^\s*(?\:{_WRAPPERS}|leverantörsfaktura|faktura|betalning|inbetalning)\M' THEN NULL
      ELSE nullif(btrim({expression}), '')
    END
  )"""


_IS_READER = text("SELECT app.current_user_id() IS NULL OR public.caller_is_company_member(CAST(:company_id AS uuid))")

_USAGE_STATS = text(f"""
  SELECT CAST(jsonb_build_object(
    'account_usage',
    (
      SELECT coalesce(
        jsonb_agg(
          jsonb_build_object(
            'account_number', au.account_number,
            'account_name', au.account_name,
            'postings', au.postings,
            'last_used', au.last_used
          )
          ORDER BY au.postings DESC, au.account_number
        ),
        '[]'::jsonb
      )
      FROM (
        SELECT
          l.account_number,
          max(coa.account_name) AS account_name,
          count(*)::bigint AS postings,
          max(je.entry_date) AS last_used
        FROM public.journal_entry_lines l
        JOIN public.journal_entries je ON je.id = l.journal_entry_id
        LEFT JOIN public.chart_of_accounts coa
          ON coa.company_id = CAST(:company_id AS uuid)
         AND coa.account_number = l.account_number
        WHERE je.company_id = CAST(:company_id AS uuid)
          AND je.status = 'posted'
          -- Stornos annul: counting their swapped lines re-inflates the
          -- account the correction moved away from. Corrections stay.
          AND je.source_type <> 'storno'
          AND je.entry_date >= CAST(:from_date AS date)
        GROUP BY l.account_number
        ORDER BY count(*) DESC, l.account_number
        LIMIT 20
      ) au
    ),
    'counterparty_patterns',
    (
      -- The counterparty is read off the same text the counterparty
      -- templates learn from and match on (counterparty-templates.ts):
      -- the merchant name, else the bank's original description, else the
      -- description. Most bank feeds carry no merchant name, so keying on it
      -- alone left those companies without a single pattern.
      WITH booked AS (
        SELECT
          coalesce(nullif(t.merchant_name, ''), nullif(t.original_description, ''), t.description) AS raw_name,
          t.category,
          t.journal_entry_id,
          t.date
        FROM public.transactions t
        JOIN public.journal_entries je ON je.id = t.journal_entry_id
        WHERE t.company_id = CAST(:company_id AS uuid)
          AND t.journal_entry_id IS NOT NULL
          AND je.status = 'posted'
          -- Defensive: no code path should link a transaction to a storno
          -- (correctEntry relinks to the correction, reverseEntry unlinks),
          -- but legacy rows may predate the unlink behavior. Corrections are
          -- deliberately NOT excluded: they are the live booking.
          AND je.source_type <> 'storno'
          AND t.date >= CAST(:from_date AS date)
      ),
      keyed AS (
        -- As the templates: a text that only says how it was paid ("INTERNET
        -- BET 4", "Insättning") names no one (grant_names_counterparty, the
        -- mirror of namesCounterparty), and a key shorter than two characters
        -- (an all-digit or reference-only label) is no identity. The key is
        -- normalize_counterparty_key, the categorization_templates key.
        SELECT n.counterparty_key, b.raw_name, b.category, b.journal_entry_id, b.date
        FROM booked b
        CROSS JOIN LATERAL (SELECT public.normalize_counterparty_key(b.raw_name) AS counterparty_key) n
        WHERE {names_counterparty_sql("b.raw_name")}
          AND char_length(n.counterparty_key) >= 2
      ),
      totals AS (
        SELECT
          counterparty_key,
          -- A bank's own text can run to 255 characters; 60 keeps the
          -- briefing payload in budget (no merchant name is that long).
          left(mode() WITHIN GROUP (ORDER BY raw_name), 60) AS display_name,
          count(*)::bigint AS occurrences,
          max(date) AS last_booked
        FROM keyed
        GROUP BY counterparty_key
      ),
      dominant_category AS (
        SELECT DISTINCT ON (counterparty_key)
          counterparty_key,
          category,
          cnt
        FROM (
          SELECT counterparty_key, category, count(*)::bigint AS cnt
          FROM keyed
          WHERE category IS NOT NULL AND category <> 'uncategorized'
          GROUP BY counterparty_key, category
        ) c
        ORDER BY counterparty_key, cnt DESC, category
      ),
      dominant_account AS (
        SELECT DISTINCT ON (counterparty_key)
          counterparty_key,
          account_number
        FROM (
          SELECT b.counterparty_key, l.account_number, count(*)::bigint AS cnt
          FROM keyed b
          JOIN public.journal_entry_lines l ON l.journal_entry_id = b.journal_entry_id
          WHERE l.account_number NOT LIKE '19%'
            AND NOT EXISTS (SELECT 1 FROM public.cash_accounts ca
              WHERE ca.company_id = CAST(:company_id AS uuid) AND ca.kind = 'card' AND ca.ledger_account = l.account_number)
            -- Exclude VAT accounts (26xx): on a reverse-charge purchase the
            -- expense, 2645 and 2614 lines tie, and the account_number
            -- tiebreak would otherwise pick the low VAT number over the
            -- expense. 26xx is always moms, never the informative contra.
            AND l.account_number NOT LIKE '26%'
          GROUP BY b.counterparty_key, l.account_number
        ) a
        ORDER BY counterparty_key, cnt DESC, account_number
      )
      SELECT coalesce(
        jsonb_agg(
          jsonb_build_object(
            'counterparty', t.display_name,
            'counterparty_key', t.counterparty_key,
            'occurrences', t.occurrences,
            'last_booked', t.last_booked,
            'dominant_category', dc.category,
            'dominant_category_count', coalesce(dc.cnt, 0),
            'dominant_account_number', da.account_number
          )
          ORDER BY t.occurrences DESC, t.display_name
        ),
        '[]'::jsonb
      )
      FROM (
        SELECT * FROM totals ORDER BY occurrences DESC, display_name LIMIT 25
      ) t
      LEFT JOIN dominant_category dc ON dc.counterparty_key = t.counterparty_key
      LEFT JOIN dominant_account da ON da.counterparty_key = t.counterparty_key
    ),
    'supplier_patterns',
    (
      -- AP-side booking patterns: bank-transaction patterns only see bank
      -- rows, so an invoice-heavy company would be half blind without this.
      -- Supplier identity here is exact (FK), no
      -- normalization needed.
      WITH sinv AS (
        SELECT si.id, si.supplier_id, s.name AS supplier_name,
               si.invoice_date, si.vat_treatment
        FROM public.supplier_invoices si
        JOIN public.suppliers s ON s.id = si.supplier_id
        WHERE si.company_id = CAST(:company_id AS uuid)
          AND si.invoice_date >= CAST(:from_date AS date)
          -- Reversed bookings and credited invoices are undone business;
          -- credit notes repeat their original's accounts with flipped sign.
          AND si.status NOT IN ('reversed', 'credited')
          AND si.is_credit_note = false
      ),
      totals AS (
        SELECT
          supplier_id,
          max(supplier_name) AS supplier_name,
          count(*)::bigint AS invoices,
          max(invoice_date) AS last_invoice,
          mode() WITHIN GROUP (ORDER BY vat_treatment) AS dominant_vat
        FROM sinv
        GROUP BY supplier_id
      ),
      dominant_account AS (
        -- Invoices (not lines) touching each account, so a many-line invoice
        -- does not outvote ten single-line ones.
        SELECT DISTINCT ON (supplier_id)
          supplier_id,
          account_number,
          cnt
        FROM (
          SELECT v.supplier_id, i.account_number, count(DISTINCT v.id)::bigint AS cnt
          FROM sinv v
          JOIN public.supplier_invoice_items i ON i.supplier_invoice_id = v.id
          -- The invoice's kontering only. Rows on 26xx (moms), 244x (the
          -- skuld), 19xx (bank) and 3740 (öresavrundning) are legal rows,
          -- booked as they stand (20260928150100), but they recur on every
          -- invoice whatever it bought: counted, a 2641 row ties with the
          -- cost row and wins the account_number tiebreak (crm#1310).
          WHERE i.account_number NOT LIKE '19%'
            AND NOT EXISTS (SELECT 1 FROM public.cash_accounts ca
              WHERE ca.company_id = CAST(:company_id AS uuid) AND ca.kind = 'card' AND ca.ledger_account = i.account_number)
            AND i.account_number NOT LIKE '244%'
            AND i.account_number NOT LIKE '26%'
            AND i.account_number <> '3740'
          GROUP BY v.supplier_id, i.account_number
        ) a
        ORDER BY supplier_id, cnt DESC, account_number
      )
      SELECT coalesce(
        jsonb_agg(
          jsonb_build_object(
            'supplier', t.supplier_name,
            'invoices', t.invoices,
            'last_invoice', t.last_invoice,
            'vat_treatment', t.dominant_vat,
            'dominant_account_number', da.account_number,
            'dominant_account_count', coalesce(da.cnt, 0)
          )
          ORDER BY t.invoices DESC, t.supplier_name
        ),
        '[]'::jsonb
      )
      FROM (
        SELECT * FROM totals ORDER BY invoices DESC, supplier_name LIMIT 15
      ) t
      LEFT JOIN dominant_account da ON da.supplier_id = t.supplier_id
    ),
    'imported_counterparty_patterns',
    (
      -- Imported verifikat as a second basis (migration 20261109090100).
      -- Counts only: ledger-context.ts applies the floors.
      WITH cards AS (
        SELECT coalesce(array_agg(ca.ledger_account), '{{}}'::text[]) AS accounts
        FROM public.cash_accounts ca
        WHERE ca.company_id = CAST(:company_id AS uuid)
          AND ca.kind = 'card'
      ),
      vouchers AS MATERIALIZED (
        -- One pass over the lines: how the verifikat settles, its booking
        -- accounts (not money, reskontra, moms or öresavrundning) and its
        -- moms legs.
        SELECT
          je.id,
          je.entry_date,
          je.description,
          CASE
            WHEN bool_or(l.account_number LIKE '244%') THEN 'payable'
            WHEN bool_or(l.account_number LIKE '151%') THEN 'receivable'
            ELSE 'bank'
          END AS settled_via,
          array_agg(DISTINCT l.account_number) FILTER (
            WHERE l.account_number NOT LIKE '19%'
              AND l.account_number <> ALL (c.accounts)
              AND l.account_number NOT LIKE '244%'
              AND l.account_number NOT LIKE '151%'
              AND l.account_number NOT LIKE '26%'
              AND l.account_number <> '3740'
          ) AS booking_accounts,
          abs(sum(l.debit_amount - l.credit_amount) FILTER (
            WHERE l.account_number NOT LIKE '19%'
              AND l.account_number <> ALL (c.accounts)
              AND l.account_number NOT LIKE '244%'
              AND l.account_number NOT LIKE '151%'
              AND l.account_number NOT LIKE '26%'
              AND l.account_number <> '3740'
          )) AS booking_net,
          abs(sum(l.debit_amount - l.credit_amount) FILTER (
            WHERE l.account_number IN ('2640', '2641')
          )) AS input_vat,
          array_agg(DISTINCT CASE
            WHEN l.account_number IN ('2610', '2611', '2612', '2613', '2616') THEN 'standard_25'
            WHEN l.account_number IN ('2620', '2621', '2622', '2623', '2626') THEN 'reduced_12'
            ELSE 'reduced_6'
          END) FILTER (
            WHERE l.account_number IN ('2610', '2611', '2612', '2613', '2616',
                                       '2620', '2621', '2622', '2623', '2626',
                                       '2630', '2631', '2632', '2633', '2636')
          ) AS output_rates,
          bool_or(l.account_number = '2647') AS reverse_charge_domestic,
          bool_or(l.account_number = '2645') AS reverse_charge_abroad,
          -- Import legs, the clearing account and anything else in 26xx:
          -- the rate cannot be read off them.
          bool_or(l.account_number LIKE '26%' AND l.account_number NOT IN (
            '2610', '2611', '2612', '2613', '2616',
            '2620', '2621', '2622', '2623', '2626',
            '2630', '2631', '2632', '2633', '2636',
            '2614', '2624', '2634', '2640', '2641', '2645', '2647'
          )) AS other_vat
        FROM public.journal_entries je
        CROSS JOIN cards c
        JOIN public.journal_entry_lines l ON l.journal_entry_id = je.id
        WHERE je.company_id = CAST(:company_id AS uuid)
          AND je.status = 'posted'
          AND je.source_type = 'import'
          AND je.entry_date >= CAST(:from_date AS date)
        GROUP BY je.id, je.entry_date, je.description
        -- Settled through money or through reskontra, not both (a payment)
        -- and not neither (an accrual, depreciation, the VAT transfer).
        HAVING bool_or(l.account_number LIKE '19%' OR l.account_number = ANY (c.accounts))
           <> bool_or(l.account_number LIKE '244%' OR l.account_number LIKE '151%')
      ),
      named AS MATERIALIZED (
        SELECT
          v.id,
          v.entry_date,
          v.settled_via,
          v.booking_accounts,
          {imported_voucher_counterparty_sql("v.description")} AS raw_name,
          CASE
            WHEN v.reverse_charge_domestic THEN 'reverse_charge_domestic'
            WHEN v.reverse_charge_abroad THEN 'reverse_charge'
            WHEN v.other_vat THEN NULL
            WHEN cardinality(v.output_rates) = 1 AND v.input_vat IS NULL THEN v.output_rates[1]
            WHEN v.output_rates IS NULL AND v.input_vat > 0 AND v.booking_net > 0 THEN
              CASE
                WHEN abs(v.input_vat / v.booking_net - 0.25) <= 0.015 THEN 'standard_25'
                WHEN abs(v.input_vat / v.booking_net - 0.12) <= 0.015 THEN 'reduced_12'
                WHEN abs(v.input_vat / v.booking_net - 0.06) <= 0.015 THEN 'reduced_6'
              END
          END AS vat_treatment
        FROM vouchers v
        WHERE v.booking_accounts IS NOT NULL
      ),
      names AS MATERIALIZED (
        -- Keyed once per distinct name: a counterparty's name repeats on all
        -- its verifikat once the wrapper and number are gone, and the key
        -- function is the expensive step.
        SELECT d.raw_name, public.normalize_counterparty_key(d.raw_name) AS counterparty_key
        FROM (SELECT DISTINCT raw_name FROM named WHERE raw_name IS NOT NULL) d
        WHERE {names_counterparty_sql("d.raw_name")}
      ),
      keyed AS (
        SELECT n.*, k.counterparty_key
        FROM named n
        JOIN names k ON k.raw_name = n.raw_name
        WHERE char_length(k.counterparty_key) >= 2
      ),
      booking AS (
        SELECT k.counterparty_key, a.account_number, k.vat_treatment
        FROM keyed k
        CROSS JOIN LATERAL unnest(k.booking_accounts) AS a(account_number)
      ),
      totals AS (
        SELECT
          counterparty_key,
          left(mode() WITHIN GROUP (ORDER BY raw_name), 60) AS display_name,
          count(*)::bigint AS vouchers,
          max(entry_date) AS last_booked,
          mode() WITHIN GROUP (ORDER BY settled_via) AS settled_via
        FROM keyed
        GROUP BY counterparty_key
      ),
      dominant_account AS (
        SELECT DISTINCT ON (counterparty_key)
          counterparty_key,
          account_number,
          cnt
        FROM (
          SELECT counterparty_key, account_number, count(*)::bigint AS cnt
          FROM booking
          GROUP BY counterparty_key, account_number
        ) a
        ORDER BY counterparty_key, cnt DESC, account_number
      ),
      dominant_vat AS (
        -- Read on the verifikat that carry the dominant account only.
        SELECT DISTINCT ON (b.counterparty_key)
          b.counterparty_key,
          b.vat_treatment,
          count(*)::bigint AS cnt
        FROM booking b
        JOIN dominant_account d
          ON d.counterparty_key = b.counterparty_key
         AND d.account_number = b.account_number
        WHERE b.vat_treatment IS NOT NULL
        GROUP BY b.counterparty_key, b.vat_treatment
        ORDER BY b.counterparty_key, count(*) DESC, b.vat_treatment
      )
      SELECT coalesce(
        jsonb_agg(
          jsonb_build_object(
            'counterparty', t.display_name,
            'counterparty_key', t.counterparty_key,
            'vouchers', t.vouchers,
            'last_booked', t.last_booked,
            'settled_via', t.settled_via,
            'dominant_account_number', da.account_number,
            'dominant_account_count', coalesce(da.cnt, 0),
            'vat_treatment', dv.vat_treatment,
            'vat_treatment_count', coalesce(dv.cnt, 0)
          )
          ORDER BY t.vouchers DESC, t.display_name
        ),
        '[]'::jsonb
      )
      FROM (
        SELECT * FROM totals ORDER BY vouchers DESC, display_name LIMIT 25
      ) t
      LEFT JOIN dominant_account da ON da.counterparty_key = t.counterparty_key
      LEFT JOIN dominant_vat dv ON dv.counterparty_key = t.counterparty_key
    ),
    'vat_treatments_used',
    (
      SELECT coalesce(jsonb_agg(DISTINCT vt), '[]'::jsonb)
      FROM (
        SELECT i.vat_treatment AS vt
        FROM public.invoices i
        WHERE i.company_id = CAST(:company_id AS uuid)
          AND i.invoice_date >= CAST(:from_date AS date)
          AND i.vat_treatment IS NOT NULL
        UNION
        SELECT si.vat_treatment AS vt
        FROM public.supplier_invoices si
        WHERE si.company_id = CAST(:company_id AS uuid)
          AND si.invoice_date >= CAST(:from_date AS date)
          AND si.vat_treatment IS NOT NULL
      ) treatments
    ),
    'median_booking_lag_days',
    (
      -- committed_at (when the voucher was POSTED), not entry_date (the
      -- accounting date the bank flow sets to the transaction date, making
      -- entry_date - date a ~0 tautology). This is real posting promptness.
      SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY (je.committed_at::date - t.date))
      FROM public.transactions t
      JOIN public.journal_entries je ON je.id = t.journal_entry_id
      WHERE t.company_id = CAST(:company_id AS uuid)
        AND je.status = 'posted'
        -- A legacy transaction still linked to a storno (a reversal posted
        -- long after the transaction) would inject a spurious large lag into
        -- the very metric this migration exists to make honest. Exclude it,
        -- matching account_usage and counterparty_patterns.
        AND je.source_type <> 'storno'
        AND je.committed_at IS NOT NULL
        AND t.date >= CAST(:from_date AS date)
    )
  ) AS text)
""")

_DEEP_CONTEXT = text("""
  SELECT CAST(jsonb_build_object(
    'counterparty_entities',
    (
      WITH booked AS (
        SELECT
          public.normalize_counterparty_key(t.merchant_name) AS k,
          t.merchant_name,
          t.journal_entry_id,
          t.date,
          -- SEK, or NULL when no SEK value can be established. NULL is the whole
          -- point: it drops out of sum() below instead of entering the total at
          -- its foreign face value.
          CASE
            -- SEK row: amount_sek is NULL here by design and `amount` already IS
            -- kronor, so this is the pre-existing coalesce untouched.
            WHEN upper(coalesce(nullif(btrim(t.currency), ''), 'SEK')) = 'SEK'
              THEN abs(coalesce(t.amount_sek, t.amount))
            -- Foreign row converted at ingest.
            WHEN t.amount_sek IS NOT NULL
              THEN abs(t.amount_sek)
            -- Foreign row carrying the rate it was recorded at.
            WHEN t.exchange_rate IS NOT NULL AND t.exchange_rate > 0
              THEN round(abs(t.amount) * t.exchange_rate, 2)
            -- Foreign row with neither: unknown in SEK, never assumed.
            ELSE NULL
          END AS amount
        FROM public.transactions t
        JOIN public.journal_entries je ON je.id = t.journal_entry_id
        WHERE t.company_id = CAST(:company_id AS uuid)
          AND t.journal_entry_id IS NOT NULL
          AND je.status = 'posted'
          AND je.source_type <> 'storno'
          AND t.merchant_name IS NOT NULL
          AND trim(t.merchant_name) <> ''
          AND (CAST(:from_date AS date) IS NULL OR t.date >= CAST(:from_date AS date))
      ),
      keyed AS (SELECT * FROM booked WHERE k <> ''),
      -- Median gap between distinct booking dates -> recurrence cadence.
      distinct_dates AS (SELECT DISTINCT k, date FROM keyed),
      gaps AS (
        SELECT k, (date - lag(date) OVER (PARTITION BY k ORDER BY date)) AS gap
        FROM distinct_dates
      ),
      recur AS (
        SELECT k, round(percentile_cont(0.5) WITHIN GROUP (ORDER BY gap))::int AS cadence_days
        FROM gaps WHERE gap IS NOT NULL GROUP BY k
      ),
      -- Dominant contra account + its share, over the entity's verifikat lines.
      -- Rows with no SEK value stay in here on purpose: which account a booking
      -- went to is a fact that does not depend on the currency.
      acct_counts AS (
        SELECT b.k, l.account_number, count(*)::bigint AS cnt
        FROM keyed b
        JOIN public.journal_entry_lines l ON l.journal_entry_id = b.journal_entry_id
        WHERE l.account_number NOT LIKE '19%'
          AND NOT EXISTS (SELECT 1 FROM public.cash_accounts ca
            WHERE ca.company_id = CAST(:company_id AS uuid) AND ca.kind = 'card' AND ca.ledger_account = l.account_number)
          AND l.account_number NOT LIKE '26%'
        GROUP BY b.k, l.account_number
      ),
      acct_totals AS (SELECT k, sum(cnt) AS total FROM acct_counts GROUP BY k),
      dominant_account AS (
        SELECT DISTINCT ON (ac.k) ac.k, ac.account_number, ac.cnt, at.total
        FROM acct_counts ac JOIN acct_totals at ON at.k = ac.k
        ORDER BY ac.k, ac.cnt DESC, ac.account_number
      ),
      agg AS (
        SELECT
          k,
          mode() WITHIN GROUP (ORDER BY merchant_name) AS display_name,
          count(*)::bigint AS occurrences,
          count(DISTINCT merchant_name)::int AS variant_count,
          (array_agg(DISTINCT merchant_name))[1:8] AS variants,
          -- sum() skips the NULLs from case 4. COALESCE keeps the field a number
          -- when every row was unconvertible.
          coalesce(sum(amount), 0) AS total_amount,
          (count(*) FILTER (WHERE amount IS NULL))::int AS unconverted_fx_count,
          min(date) AS first_seen,
          max(date) AS last_seen
        FROM keyed GROUP BY k
      )
      SELECT coalesce(
        jsonb_agg(
          jsonb_build_object(
            'name', a.display_name,
            'key', a.k,
            'variants', to_jsonb(a.variants),
            'variant_count', a.variant_count,
            'occurrences', a.occurrences,
            'total_amount', round(a.total_amount)::bigint,
            -- Bookings whose SEK value could not be established, and which are
            -- therefore NOT in total_amount above.
            'unconverted_fx_count', a.unconverted_fx_count,
            'first_seen', a.first_seen,
            'last_seen', a.last_seen,
            'cadence_days', r.cadence_days,
            'dominant_account_number', da.account_number,
            -- Laplace-smoothed: n=1 no longer reads as 100%.
            'dominant_account_share',
              CASE WHEN da.total > 0 THEN round((da.cnt + 1)::numeric / (da.total + 2), 2) ELSE NULL END,
            'dominant_account_count', da.cnt,
            'dominant_account_total', da.total
          )
          ORDER BY a.occurrences DESC, a.total_amount DESC, a.display_name
        ),
        '[]'::jsonb
      )
      FROM (SELECT * FROM agg ORDER BY occurrences DESC, total_amount DESC, display_name LIMIT 40) a
      LEFT JOIN recur r ON r.k = a.k
      LEFT JOIN dominant_account da ON da.k = a.k
    ),
    'supplier_entities',
    (
      WITH sinv AS (
        SELECT si.id, si.supplier_id, s.name AS supplier_name,
               si.invoice_date, si.vat_treatment,
               -- Same four cases as the counterparty side. total_sek is NULL on
               -- every foreign invoice registered without an exchange_rate, so
               -- case 4 is the live cohort here, not an edge case.
               CASE
                 WHEN upper(coalesce(nullif(btrim(si.currency), ''), 'SEK')) = 'SEK'
                   THEN coalesce(si.total_sek, si.total, 0)
                 WHEN si.total_sek IS NOT NULL
                   THEN si.total_sek
                 WHEN si.exchange_rate IS NOT NULL AND si.exchange_rate > 0
                   THEN round(coalesce(si.total, 0) * si.exchange_rate, 2)
                 ELSE NULL
               END AS amount
        FROM public.supplier_invoices si
        JOIN public.suppliers s ON s.id = si.supplier_id
        WHERE si.company_id = CAST(:company_id AS uuid)
          AND si.status NOT IN ('reversed', 'credited')
          AND si.is_credit_note = false
          AND (CAST(:from_date AS date) IS NULL OR si.invoice_date >= CAST(:from_date AS date))
      ),
      distinct_dates AS (SELECT DISTINCT supplier_id, invoice_date FROM sinv),
      gaps AS (
        SELECT supplier_id,
               (invoice_date - lag(invoice_date) OVER (PARTITION BY supplier_id ORDER BY invoice_date)) AS gap
        FROM distinct_dates
      ),
      recur AS (
        SELECT supplier_id, round(percentile_cont(0.5) WITHIN GROUP (ORDER BY gap))::int AS cadence_days
        FROM gaps WHERE gap IS NOT NULL GROUP BY supplier_id
      ),
      acct_counts AS (
        SELECT v.supplier_id, i.account_number, count(DISTINCT v.id)::bigint AS cnt
        FROM sinv v JOIN public.supplier_invoice_items i ON i.supplier_invoice_id = v.id
        -- The invoice's kontering only, as in get_ledger_usage_stats: moms,
        -- skuld, bank and öresavrundning rows are not where the cost goes,
        -- and counted they also inflate dominant_account_total (crm#1310).
        WHERE i.account_number NOT LIKE '19%'
          AND NOT EXISTS (SELECT 1 FROM public.cash_accounts ca
            WHERE ca.company_id = CAST(:company_id AS uuid) AND ca.kind = 'card' AND ca.ledger_account = i.account_number)
          AND i.account_number NOT LIKE '244%'
          AND i.account_number NOT LIKE '26%'
          AND i.account_number <> '3740'
        GROUP BY v.supplier_id, i.account_number
      ),
      acct_totals AS (SELECT supplier_id, sum(cnt) AS total FROM acct_counts GROUP BY supplier_id),
      dominant_account AS (
        SELECT DISTINCT ON (ac.supplier_id) ac.supplier_id, ac.account_number, ac.cnt, at.total
        FROM acct_counts ac JOIN acct_totals at ON at.supplier_id = ac.supplier_id
        ORDER BY ac.supplier_id, ac.cnt DESC, ac.account_number
      ),
      agg AS (
        SELECT
          supplier_id,
          max(supplier_name) AS supplier_name,
          count(*)::bigint AS occurrences,
          coalesce(sum(amount), 0) AS total_amount,
          (count(*) FILTER (WHERE amount IS NULL))::int AS unconverted_fx_count,
          min(invoice_date) AS first_seen,
          max(invoice_date) AS last_seen,
          mode() WITHIN GROUP (ORDER BY vat_treatment) AS dominant_vat
        FROM sinv GROUP BY supplier_id
      )
      SELECT coalesce(
        jsonb_agg(
          jsonb_build_object(
            'name', a.supplier_name,
            'key', a.supplier_id::text,
            'variants', to_jsonb(ARRAY[a.supplier_name]),
            'variant_count', 1,
            'occurrences', a.occurrences,
            'total_amount', round(a.total_amount)::bigint,
            -- Invoices whose SEK total could not be established, and which are
            -- therefore NOT in total_amount above.
            'unconverted_fx_count', a.unconverted_fx_count,
            'first_seen', a.first_seen,
            'last_seen', a.last_seen,
            'cadence_days', r.cadence_days,
            'dominant_account_number', da.account_number,
            -- Laplace-smoothed: n=1 no longer reads as 100%.
            'dominant_account_share',
              CASE WHEN da.total > 0 THEN round((da.cnt + 1)::numeric / (da.total + 2), 2) ELSE NULL END,
            'dominant_account_count', da.cnt,
            'dominant_account_total', da.total,
            'dominant_vat', a.dominant_vat
          )
          ORDER BY a.occurrences DESC, a.total_amount DESC, a.supplier_name
        ),
        '[]'::jsonb
      )
      FROM (SELECT * FROM agg ORDER BY occurrences DESC, total_amount DESC, supplier_name LIMIT 20) a
      LEFT JOIN recur r ON r.supplier_id = a.supplier_id
      LEFT JOIN dominant_account da ON da.supplier_id = a.supplier_id
    )
  ) AS text)
""")


async def get_ledger_usage_stats(session: AsyncSession, company_id: UUID | str, from_date: date) -> dict[str, Any]:
  """The company's posted-ledger usage since `from_date` as the RPC's jsonb: account_usage, counterparty_patterns (booked bank
  rows), supplier_patterns, imported_counterparty_patterns (imported verifikat), vat_treatments_used and
  median_booking_lag_days. A counterparty's dominant account is never its settlement, moms or card ledger."""
  stats = await _read(session, _USAGE_STATS, company_id, from_date, "get_ledger_usage_stats")
  if stats is not None:
    return stats
  sections = ("account_usage", "counterparty_patterns", "supplier_patterns", "imported_counterparty_patterns", "vat_treatments_used")
  return {**{section: [] for section in sections}, "median_booking_lag_days": None}


async def get_ledger_deep_context(session: AsyncSession, company_id: UUID | str, from_date: date | None = None) -> dict[str, Any]:
  """The entity-resolved ledger analysis as the RPC's jsonb, over all history without a `from_date`: counterparty_entities and
  supplier_entities. total_amount is kronor only: a foreign row with neither a SEK value nor a rate is left out of it and
  counted in unconverted_fx_count."""
  deep = await _read(session, _DEEP_CONTEXT, company_id, from_date, "get_ledger_deep_context")
  return {"counterparty_entities": [], "supplier_entities": []} if deep is None else deep


async def _read(session: AsyncSession, statement: TextClause, company_id: UUID | str, from_date: date | None, name: str) -> dict[str, Any] | None:
  """The statement's document, or None when the signed-in user may not read the company."""
  company = {"company_id": str(company_id)}
  try:
    if not (await session.execute(_IS_READER, company)).scalar_one():
      return None
    document = (await session.execute(statement, {**company, "from_date": from_date})).scalar_one()
  except DBAPIError as error:
    raise db_error(error, f"{name} failed") from error
  return dict(json.loads(document))
