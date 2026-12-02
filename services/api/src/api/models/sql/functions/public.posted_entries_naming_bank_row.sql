CREATE FUNCTION public.posted_entries_naming_bank_row(p_company_id uuid, p_transaction_id uuid) RETURNS SETOF uuid
    LANGUAGE plpgsql STABLE
    SET search_path TO ''
    AS $$
BEGIN
  -- The verifikat the bank row is the source of.
  RETURN QUERY SELECT j.id FROM public.journal_entries j
    WHERE j.company_id = p_company_id AND j.status = 'posted'
      AND j.source_type = 'bank_transaction' AND j.source_id = p_transaction_id;
  -- The verifikat whose bank booking context names the bank row. GIN lookup
  -- first, the company on its hits: OFFSET 0 keeps the company predicate out
  -- of the scan, where the planner would AND in the company index.
  RETURN QUERY SELECT x.id FROM (
      SELECT j.id, j.company_id FROM public.journal_entries j
      WHERE j.status = 'posted'
        AND j.bank_booking_context @> jsonb_build_array(jsonb_build_object('transaction_id', p_transaction_id))
      OFFSET 0
    ) x
    WHERE x.company_id = p_company_id;
END;
$$;
