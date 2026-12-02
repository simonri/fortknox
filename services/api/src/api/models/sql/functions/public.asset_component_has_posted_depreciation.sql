CREATE FUNCTION public.asset_component_has_posted_depreciation(p_component_id uuid) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO ''
    AS $$
  SELECT EXISTS (
    SELECT 1
      FROM public.depreciation_schedule_components dsc
      JOIN public.depreciation_schedules ds ON ds.id = dsc.schedule_id
     WHERE dsc.component_id = p_component_id
       AND ds.journal_entry_id IS NOT NULL
  ) OR EXISTS (
    SELECT 1
      FROM public.asset_value_adjustments v
      JOIN public.journal_entries je ON je.id = v.journal_entry_id AND je.status = 'posted'
     WHERE v.component_id = p_component_id
  );
$$;
