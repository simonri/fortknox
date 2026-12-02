CREATE FUNCTION public.collection_forward_case_for_invoice(p_company_id uuid, p_invoice_id uuid, p_include_closed_paid boolean) RETURNS uuid
    LANGUAGE sql STABLE
    SET search_path TO 'public'
    AS $$
  SELECT c.id
    FROM public.collection_cases c
   WHERE c.company_id = p_company_id
     AND c.invoice_id = p_invoice_id
     AND c.submission_status IN ('submitted', 'registered')
     AND (
       c.is_open
       OR (p_include_closed_paid
           AND c.close_reason = 'paid'
           AND c.closed_at > now() - interval '90 days')
     )
   ORDER BY c.is_open DESC, c.created_at DESC
   LIMIT 1
$$;
