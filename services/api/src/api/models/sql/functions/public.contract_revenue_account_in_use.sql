CREATE FUNCTION public.contract_revenue_account_in_use(p_company_id uuid, p_account text) RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO ''
    AS $$
  SELECT EXISTS (
    SELECT 1
      FROM public.journal_entry_lines l
      JOIN public.journal_entries e ON e.id = l.journal_entry_id
     WHERE e.company_id = p_company_id
       AND e.status IN ('posted', 'reversed')
       AND l.account_number = p_account
       AND e.id NOT IN (SELECT r.id FROM public.contract_revenue_entry_ids(p_company_id) AS r(id))
  )
$$;
