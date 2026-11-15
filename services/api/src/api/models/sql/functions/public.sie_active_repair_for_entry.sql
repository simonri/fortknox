CREATE FUNCTION public.sie_active_repair_for_entry(p_entry_id uuid) RETURNS uuid
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
  SELECT i.import_id FROM public.sie_duplicate_repair_items i JOIN public.sie_imports j ON j.id=i.import_id
    WHERE (i.keep_entry_id=p_entry_id OR i.reverse_entry_id=p_entry_id)
      AND (coalesce((CASE WHEN app.current_user_id() IS NOT NULL THEN 'authenticated' END),'') <> 'authenticated' OR public.caller_is_company_member(i.company_id))
      AND j.job_state NOT IN ('completed','undone','failed') LIMIT 1;
$$;
