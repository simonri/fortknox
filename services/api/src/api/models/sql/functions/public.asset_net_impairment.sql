CREATE FUNCTION public.asset_net_impairment(p_asset_id uuid, p_component_id uuid) RETURNS numeric
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO ''
    AS $$
  SELECT coalesce(sum(CASE WHEN v.kind = 'impairment' THEN v.amount ELSE -v.amount END), 0)
    FROM public.asset_value_adjustments v
    JOIN public.journal_entries je ON je.id = v.journal_entry_id AND je.status = 'posted'
   WHERE v.asset_id = p_asset_id
     AND v.component_id IS NOT DISTINCT FROM p_component_id;
$$;
