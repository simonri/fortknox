CREATE FUNCTION public.contract_revenue_entry_ids(p_company_id uuid) RETURNS SETOF uuid
    LANGUAGE sql STABLE
    SET search_path TO ''
    AS $$
  WITH RECURSIVE family(id) AS (
    SELECT b.journal_entry_id
      FROM public.contract_revenue_bookings b
     WHERE b.company_id = p_company_id
    UNION
    SELECT e.id
      FROM public.journal_entries e
      JOIN family f ON e.reverses_id = f.id OR e.correction_of_id = f.id
     WHERE e.company_id = p_company_id
       AND e.status IN ('posted', 'reversed')
  )
  SELECT f.id FROM family f
$$;
