CREATE FUNCTION public.standing_correction(p_entry_id uuid) RETURNS uuid
    LANGUAGE sql STABLE
    SET search_path TO ''
    AS $$
  WITH RECURSIVE chain AS (
    SELECT e.id, e.status, e.company_id
    FROM public.journal_entries e
    WHERE e.correction_of_id = p_entry_id
    UNION
    SELECT n.id, n.status, n.company_id
    FROM chain c
    JOIN public.journal_entries n ON n.correction_of_id = c.id
    WHERE c.status <> 'posted'
  )
  SELECT c.id
  FROM chain c
  WHERE c.status = 'posted'
    AND EXISTS (
      SELECT 1
      FROM public.journal_entry_lines l
      WHERE l.journal_entry_id = c.id
        AND (
          l.account_number LIKE '19%'
          OR l.account_number IN (SELECT ca.ledger_account FROM public.cash_accounts ca WHERE ca.company_id = c.company_id)
        )
    )
  LIMIT 1;
$$;
