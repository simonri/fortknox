CREATE FUNCTION public.asset_component_backfill_valid(p_value jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO ''
    AS $$
  SELECT CASE
    WHEN jsonb_typeof(p_value) <> 'object' THEN false
    WHEN jsonb_typeof(p_value -> 'cost') IS DISTINCT FROM 'number' THEN false
    WHEN jsonb_typeof(p_value -> 'useful_life_months') IS DISTINCT FROM 'number' THEN false
    WHEN p_value -> 'salvage_value' IS NOT NULL
         AND jsonb_typeof(p_value -> 'salvage_value') NOT IN ('number', 'null') THEN false
    ELSE (p_value ->> 'cost')::numeric > 0
         AND (p_value ->> 'useful_life_months')::numeric > 0
         AND coalesce((p_value ->> 'salvage_value')::numeric, 0) BETWEEN 0 AND (p_value ->> 'cost')::numeric
  END;
$$;
