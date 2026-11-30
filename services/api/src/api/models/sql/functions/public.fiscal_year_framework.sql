CREATE FUNCTION public.fiscal_year_framework(p_company_id uuid, p_fiscal_period_id uuid) RETURNS text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO ''
    AS $$
  SELECT coalesce(
    (SELECT f.framework
       FROM public.fiscal_period_frameworks f
      WHERE f.company_id = p_company_id AND f.fiscal_period_id = p_fiscal_period_id),
    (SELECT c.accounting_framework FROM public.companies c WHERE c.id = p_company_id),
    'k2'
  )
$$;
