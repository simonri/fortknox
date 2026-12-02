CREATE FUNCTION public.ledger_tagset_days_drift(p_company_id uuid) RETURNS TABLE(fiscal_period_id uuid, account_number text, entry_date date, tags jsonb, stored_debit numeric, journal_debit numeric, stored_credit numeric, journal_credit numeric, stored_line_count integer, journal_line_count integer)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO ''
    AS $$
  WITH journal AS (
    SELECT e.fiscal_period_id, l.account_number, e.entry_date, t.tags,
           sum(coalesce(l.debit_amount, 0)) AS debit,
           sum(coalesce(l.credit_amount, 0)) AS credit,
           count(*)::integer AS line_count
    FROM public.journal_entries e
    JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
    CROSS JOIN LATERAL (SELECT public.ledger_line_tags(l.dimensions) AS tags) t
    WHERE e.company_id = p_company_id
      AND e.status IN ('posted', 'reversed')
      AND t.tags IS NOT NULL
    GROUP BY 1, 2, 3, 4
  ),
  stored AS (
    SELECT k.*
    FROM (
      SELECT s.fiscal_period_id, s.account_number, s.entry_date, s.tags,
             sum(s.debit) AS debit, sum(s.credit) AS credit, sum(s.line_count)::integer AS line_count
      FROM public.ledger_tagset_days s
      WHERE s.company_id = p_company_id
      GROUP BY 1, 2, 3, 4
    ) k
    WHERE k.line_count <> 0 OR (k.debit, k.credit) <> (0, 0)
  )
  SELECT coalesce(s.fiscal_period_id, j.fiscal_period_id),
         coalesce(s.account_number, j.account_number),
         coalesce(s.entry_date, j.entry_date),
         coalesce(s.tags, j.tags),
         s.debit, j.debit, s.credit, j.credit, s.line_count, j.line_count
  FROM stored s
  FULL JOIN journal j
    ON j.fiscal_period_id = s.fiscal_period_id
   AND j.account_number = s.account_number
   AND j.entry_date = s.entry_date
   AND j.tags = s.tags
  WHERE (s.debit, s.credit, s.line_count) IS DISTINCT FROM (j.debit, j.credit, j.line_count)
  ORDER BY 1, 2, 3, 4
$$;
