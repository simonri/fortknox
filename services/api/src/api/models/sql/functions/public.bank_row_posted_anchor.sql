CREATE FUNCTION public.bank_row_posted_anchor(p_company_id uuid, p_transaction_id uuid, p_pointer uuid) RETURNS uuid
    LANGUAGE sql STABLE
    SET search_path TO 'public'
    AS $$
  SELECT a.journal_entry_id
  FROM public.bank_row_anchors a
  WHERE a.company_id = p_company_id
    AND a.transaction_id = p_transaction_id
    AND a.via IN ('pointer', 'link')
  ORDER BY (a.via = 'link'), a.journal_entry_id
  LIMIT 1;
$$;
