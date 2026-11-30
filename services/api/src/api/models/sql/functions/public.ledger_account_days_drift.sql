CREATE FUNCTION public.ledger_account_days_drift(p_company_id uuid) RETURNS TABLE(fiscal_period_id uuid, dim_no text, code text, account_number text, entry_date date, journal_entry_id uuid, stored_debit numeric, journal_debit numeric, stored_credit numeric, journal_credit numeric, stored_line_count integer, journal_line_count integer)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO ''
    AS $$
  WITH lines AS (
    SELECT e.fiscal_period_id, e.entry_date, l.account_number, l.debit_amount, l.credit_amount, l.dimensions
    FROM public.journal_entries e
    JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
    WHERE e.company_id = p_company_id
      AND e.status IN ('posted', 'reversed')
  ),
  journal AS (
    SELECT x.fiscal_period_id, NULL::text AS dim_no, NULL::text AS code, x.account_number, x.entry_date,
           sum(coalesce(x.debit_amount, 0)) AS debit,
           sum(coalesce(x.credit_amount, 0)) AS credit,
           sum(greatest(x.debit_amount - x.credit_amount, 0)) AS net_debit,
           sum(greatest(x.credit_amount - x.debit_amount, 0)) AS net_credit,
           count(*)::integer AS line_count
    FROM lines x
    GROUP BY 1, 2, 3, 4, 5
    UNION ALL
    SELECT x.fiscal_period_id, d.key, d.value #>> '{}', x.account_number, x.entry_date,
           sum(coalesce(x.debit_amount, 0)),
           sum(coalesce(x.credit_amount, 0)),
           sum(greatest(x.debit_amount - x.credit_amount, 0)),
           sum(greatest(x.credit_amount - x.debit_amount, 0)),
           count(*)::integer
    FROM lines x
    CROSS JOIN LATERAL jsonb_each(CASE WHEN jsonb_typeof(x.dimensions) = 'object' THEN x.dimensions ELSE '{}'::jsonb END) d
    WHERE jsonb_typeof(d.value) = 'string'
    GROUP BY 1, 2, 3, 4, 5
  ),
  stored AS (
    SELECT k.*
    FROM (
      SELECT a.fiscal_period_id, NULL::text AS dim_no, NULL::text AS code, a.account_number, a.entry_date,
             sum(a.debit) AS debit, sum(a.credit) AS credit, sum(a.net_debit) AS net_debit,
             sum(a.net_credit) AS net_credit, sum(a.line_count)::integer AS line_count
      FROM public.ledger_account_days a
      WHERE a.company_id = p_company_id
      GROUP BY 1, 2, 3, 4, 5
      UNION ALL
      SELECT d.fiscal_period_id, d.dim_no, d.code, d.account_number, d.entry_date,
             sum(d.debit), sum(d.credit), sum(d.net_debit), sum(d.net_credit), sum(d.line_count)::integer
      FROM public.ledger_dimension_days d
      WHERE d.company_id = p_company_id
      GROUP BY 1, 2, 3, 4, 5
    ) k
    WHERE k.line_count <> 0 OR (k.debit, k.credit, k.net_debit, k.net_credit) <> (0, 0, 0, 0)
  ),
  stored_locator AS (
    SELECT a.fiscal_period_id, NULL::text AS dim_no, NULL::text AS code, a.account_number, a.entry_date,
           a.voucher_number, a.journal_entry_id, a.line_count
    FROM public.ledger_account_entries a
    WHERE a.company_id = p_company_id
    UNION ALL
    SELECT d.fiscal_period_id, d.dim_no, d.code, d.account_number, d.entry_date,
           d.voucher_number, d.journal_entry_id, d.line_count
    FROM public.ledger_dimension_entries d
    WHERE d.company_id = p_company_id
  ),
  journal_locator AS (
    SELECT e.fiscal_period_id, NULL::text AS dim_no, NULL::text AS code, l.account_number, e.entry_date,
           e.voucher_number, e.id AS journal_entry_id, count(*)::integer AS line_count
    FROM public.journal_entries e
    JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
    WHERE e.company_id = p_company_id
      AND e.status IN ('posted', 'reversed')
    GROUP BY 1, 2, 3, 4, 5, 6, 7
    UNION ALL
    SELECT e.fiscal_period_id, d.key, d.value #>> '{}', l.account_number, e.entry_date,
           e.voucher_number, e.id, count(*)::integer
    FROM public.journal_entries e
    JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
    CROSS JOIN LATERAL jsonb_each(CASE WHEN jsonb_typeof(l.dimensions) = 'object' THEN l.dimensions ELSE '{}'::jsonb END) d
    WHERE e.company_id = p_company_id
      AND e.status IN ('posted', 'reversed')
      AND jsonb_typeof(d.value) = 'string'
    GROUP BY 1, 2, 3, 4, 5, 6, 7
  )
  SELECT coalesce(s.fiscal_period_id, j.fiscal_period_id),
         coalesce(s.dim_no, j.dim_no),
         coalesce(s.code, j.code),
         coalesce(s.account_number, j.account_number),
         coalesce(s.entry_date, j.entry_date),
         NULL::uuid,
         s.debit, j.debit, s.credit, j.credit, s.line_count, j.line_count
  FROM stored s
  FULL JOIN journal j
    ON j.fiscal_period_id = s.fiscal_period_id
   AND j.dim_no IS NOT DISTINCT FROM s.dim_no
   AND j.code IS NOT DISTINCT FROM s.code
   AND j.account_number = s.account_number
   AND j.entry_date = s.entry_date
  WHERE (s.debit, s.credit, s.net_debit, s.net_credit, s.line_count)
        IS DISTINCT FROM (j.debit, j.credit, j.net_debit, j.net_credit, j.line_count)
  UNION ALL
  SELECT coalesce(s.fiscal_period_id, j.fiscal_period_id),
         coalesce(s.dim_no, j.dim_no),
         coalesce(s.code, j.code),
         coalesce(s.account_number, j.account_number),
         coalesce(s.entry_date, j.entry_date),
         coalesce(s.journal_entry_id, j.journal_entry_id),
         NULL::numeric, NULL::numeric, NULL::numeric, NULL::numeric, s.line_count, j.line_count
  FROM stored_locator s
  FULL JOIN journal_locator j
    ON j.fiscal_period_id = s.fiscal_period_id
   AND j.dim_no IS NOT DISTINCT FROM s.dim_no
   AND j.code IS NOT DISTINCT FROM s.code
   AND j.account_number = s.account_number
   AND j.entry_date = s.entry_date
   AND j.voucher_number = s.voucher_number
   AND j.journal_entry_id = s.journal_entry_id
  WHERE s.line_count IS DISTINCT FROM j.line_count
  ORDER BY 1, 2, 3, 4, 5, 6
$$;
