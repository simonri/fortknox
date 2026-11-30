CREATE FUNCTION public.collection_obligation_counts(p_company_id uuid) RETURNS TABLE(open_cases integer, unbooked_collected_payments integer, unbooked_settlements integer)
    LANGUAGE sql STABLE
    SET search_path TO 'public'
    AS $$
  SELECT (SELECT count(*)::integer FROM public.collection_cases c
           WHERE c.company_id = p_company_id
             AND c.submission_status IN ('submitted', 'registered')
             AND (
               c.is_open
               OR EXISTS (
                 SELECT 1 FROM public.collection_payment_forwards f
                  WHERE f.case_id = c.id AND f.status IN ('pending', 'revert_pending')
               )
             )),
         (SELECT count(*)::integer FROM public.collection_collected_payments p
           WHERE p.company_id = p_company_id
             AND p.status IN ('pending', 'needs_review')),
         (SELECT count(*)::integer FROM public.collection_settlements s
           WHERE s.company_id = p_company_id
             AND s.status IN ('received', 'needs_mapping'))
$$;
