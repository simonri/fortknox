CREATE FUNCTION public.caller_is_company_member(p_company_id uuid) RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'public'
    AS $$
  SELECT p_company_id IS NOT NULL AND EXISTS (
    SELECT 1 FROM public.user_company_ids() AS c(id) WHERE c.id = p_company_id
  )
$$;
