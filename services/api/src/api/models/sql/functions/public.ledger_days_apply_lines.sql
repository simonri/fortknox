CREATE FUNCTION public.ledger_days_apply_lines(p_lines jsonb) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
  IF p_lines IS NULL OR jsonb_array_length(p_lines) = 0 THEN
    RETURN;
  END IF;

  PERFORM pg_advisory_xact_lock_shared(public.ledger_account_days_lock_key(c.company_id))
  FROM (
    SELECT DISTINCT (l ->> 'company_id')::uuid AS company_id
    FROM jsonb_array_elements(p_lines) l
    ORDER BY 1
  ) c;

  WITH x AS (
    SELECT r.*
    FROM jsonb_to_recordset(p_lines) AS r(
      company_id uuid, fiscal_period_id uuid, entry_date date, account_number text,
      debit_amount numeric, credit_amount numeric, dimensions jsonb, s integer)
    WHERE EXISTS (SELECT 1 FROM public.companies c WHERE c.id = r.company_id)
  )
  INSERT INTO public.ledger_account_days AS t
    (company_id, fiscal_period_id, account_number, entry_date,
     debit, credit, net_debit, net_credit, line_count, slot)
  SELECT x.company_id, x.fiscal_period_id, x.account_number, x.entry_date,
         sum(x.s * coalesce(x.debit_amount, 0)),
         sum(x.s * coalesce(x.credit_amount, 0)),
         sum(x.s * greatest(x.debit_amount - x.credit_amount, 0)),
         sum(x.s * greatest(x.credit_amount - x.debit_amount, 0)),
         sum(x.s)::integer,
         pg_backend_pid()
  FROM x
  GROUP BY 1, 2, 3, 4
  ORDER BY 1, 2, 3, 4
  ON CONFLICT (company_id, fiscal_period_id, account_number, entry_date, slot) DO UPDATE
  SET debit      = t.debit + EXCLUDED.debit,
      credit     = t.credit + EXCLUDED.credit,
      net_debit  = t.net_debit + EXCLUDED.net_debit,
      net_credit = t.net_credit + EXCLUDED.net_credit,
      line_count = t.line_count + EXCLUDED.line_count;

  WITH x AS (
    SELECT r.*
    FROM jsonb_to_recordset(p_lines) AS r(
      company_id uuid, fiscal_period_id uuid, entry_date date, account_number text,
      debit_amount numeric, credit_amount numeric, dimensions jsonb, s integer)
    WHERE EXISTS (SELECT 1 FROM public.companies c WHERE c.id = r.company_id)
  )
  INSERT INTO public.ledger_dimension_days AS t
    (company_id, fiscal_period_id, dim_no, code, account_number, entry_date,
     debit, credit, net_debit, net_credit, line_count, slot)
  SELECT x.company_id, x.fiscal_period_id, d.key, d.value #>> '{}', x.account_number, x.entry_date,
         sum(x.s * coalesce(x.debit_amount, 0)),
         sum(x.s * coalesce(x.credit_amount, 0)),
         sum(x.s * greatest(x.debit_amount - x.credit_amount, 0)),
         sum(x.s * greatest(x.credit_amount - x.debit_amount, 0)),
         sum(x.s)::integer,
         pg_backend_pid()
  FROM x
  CROSS JOIN LATERAL jsonb_each(CASE WHEN jsonb_typeof(x.dimensions) = 'object' THEN x.dimensions ELSE '{}'::jsonb END) d
  WHERE jsonb_typeof(d.value) = 'string'
  GROUP BY 1, 2, 3, 4, 5, 6
  ORDER BY 1, 2, 3, 4, 5, 6
  ON CONFLICT (company_id, fiscal_period_id, dim_no, code, account_number, entry_date, slot) DO UPDATE
  SET debit      = t.debit + EXCLUDED.debit,
      credit     = t.credit + EXCLUDED.credit,
      net_debit  = t.net_debit + EXCLUDED.net_debit,
      net_credit = t.net_credit + EXCLUDED.net_credit,
      line_count = t.line_count + EXCLUDED.line_count;

  -- Per full tag set (20261101121500): the dimension cross report reads two
  -- dimensions of the same line, which the per-dimension rows above cannot
  -- intersect. Only lines with at least one string-valued tag.
  WITH x AS (
    SELECT r.*, public.ledger_line_tags(r.dimensions) AS tags
    FROM jsonb_to_recordset(p_lines) AS r(
      company_id uuid, fiscal_period_id uuid, entry_date date, account_number text,
      debit_amount numeric, credit_amount numeric, dimensions jsonb, s integer)
    WHERE EXISTS (SELECT 1 FROM public.companies c WHERE c.id = r.company_id)
  )
  INSERT INTO public.ledger_tagset_days AS t
    (company_id, fiscal_period_id, account_number, entry_date, tags, debit, credit, line_count, slot)
  SELECT x.company_id, x.fiscal_period_id, x.account_number, x.entry_date, x.tags,
         sum(x.s * coalesce(x.debit_amount, 0)),
         sum(x.s * coalesce(x.credit_amount, 0)),
         sum(x.s)::integer,
         pg_backend_pid()
  FROM x
  WHERE x.tags IS NOT NULL
  GROUP BY 1, 2, 3, 4, 5
  ORDER BY 1, 2, 3, 4, 5
  ON CONFLICT (company_id, fiscal_period_id, account_number, entry_date, tags, slot) DO UPDATE
  SET debit      = t.debit + EXCLUDED.debit,
      credit     = t.credit + EXCLUDED.credit,
      line_count = t.line_count + EXCLUDED.line_count;

  -- The locators. Their rows are per verifikat, so concurrent writers only
  -- meet on the same verifikat: no slots needed. A row whose lines are all
  -- gone is removed.
  WITH x AS (
    SELECT r.*
    FROM jsonb_to_recordset(p_lines) AS r(
      company_id uuid, fiscal_period_id uuid, entry_date date, voucher_number integer,
      journal_entry_id uuid, account_number text, s integer)
    WHERE EXISTS (SELECT 1 FROM public.companies c WHERE c.id = r.company_id)
  )
  INSERT INTO public.ledger_account_entries AS t
    (company_id, fiscal_period_id, account_number, entry_date, voucher_number, journal_entry_id, line_count)
  SELECT x.company_id, x.fiscal_period_id, x.account_number, x.entry_date, x.voucher_number, x.journal_entry_id,
         sum(x.s)::integer
  FROM x
  GROUP BY 1, 2, 3, 4, 5, 6
  ORDER BY 1, 2, 3, 4, 5, 6
  ON CONFLICT (company_id, fiscal_period_id, account_number, entry_date, voucher_number, journal_entry_id) DO UPDATE
  SET line_count = t.line_count + EXCLUDED.line_count;

  WITH x AS (
    SELECT r.*
    FROM jsonb_to_recordset(p_lines) AS r(
      company_id uuid, fiscal_period_id uuid, entry_date date, voucher_number integer,
      journal_entry_id uuid, account_number text, dimensions jsonb, s integer)
    WHERE EXISTS (SELECT 1 FROM public.companies c WHERE c.id = r.company_id)
  )
  INSERT INTO public.ledger_dimension_entries AS t
    (company_id, fiscal_period_id, dim_no, code, account_number, entry_date, voucher_number, journal_entry_id, line_count)
  SELECT x.company_id, x.fiscal_period_id, d.key, d.value #>> '{}', x.account_number, x.entry_date,
         x.voucher_number, x.journal_entry_id, sum(x.s)::integer
  FROM x
  CROSS JOIN LATERAL jsonb_each(CASE WHEN jsonb_typeof(x.dimensions) = 'object' THEN x.dimensions ELSE '{}'::jsonb END) d
  WHERE jsonb_typeof(d.value) = 'string'
  GROUP BY 1, 2, 3, 4, 5, 6, 7, 8
  ORDER BY 1, 2, 3, 4, 5, 6, 7, 8
  ON CONFLICT (company_id, fiscal_period_id, dim_no, code, account_number, entry_date, voucher_number, journal_entry_id) DO UPDATE
  SET line_count = t.line_count + EXCLUDED.line_count;

  IF EXISTS (SELECT 1 FROM jsonb_array_elements(p_lines) l WHERE (l ->> 's')::integer < 0) THEN
    DELETE FROM public.ledger_account_entries t
    USING (
      SELECT DISTINCT r.company_id, r.fiscal_period_id, r.account_number, r.entry_date, r.voucher_number, r.journal_entry_id
      FROM jsonb_to_recordset(p_lines) AS r(
        company_id uuid, fiscal_period_id uuid, entry_date date, voucher_number integer,
        journal_entry_id uuid, account_number text, s integer)
      WHERE r.s < 0
    ) k
    WHERE t.company_id = k.company_id
      AND t.fiscal_period_id = k.fiscal_period_id
      AND t.account_number = k.account_number
      AND t.entry_date = k.entry_date
      AND t.voucher_number = k.voucher_number
      AND t.journal_entry_id = k.journal_entry_id
      AND t.line_count <= 0;

    DELETE FROM public.ledger_dimension_entries t
    USING (
      SELECT DISTINCT r.company_id, r.fiscal_period_id, d.key AS dim_no, d.value #>> '{}' AS code,
             r.account_number, r.entry_date, r.voucher_number, r.journal_entry_id
      FROM jsonb_to_recordset(p_lines) AS r(
        company_id uuid, fiscal_period_id uuid, entry_date date, voucher_number integer,
        journal_entry_id uuid, account_number text, dimensions jsonb, s integer)
      CROSS JOIN LATERAL jsonb_each(CASE WHEN jsonb_typeof(r.dimensions) = 'object' THEN r.dimensions ELSE '{}'::jsonb END) d
      WHERE r.s < 0
        AND jsonb_typeof(d.value) = 'string'
    ) k
    WHERE t.company_id = k.company_id
      AND t.fiscal_period_id = k.fiscal_period_id
      AND t.dim_no = k.dim_no
      AND t.code = k.code
      AND t.account_number = k.account_number
      AND t.entry_date = k.entry_date
      AND t.voucher_number = k.voucher_number
      AND t.journal_entry_id = k.journal_entry_id
      AND t.line_count <= 0;
  END IF;
END;
$$;
