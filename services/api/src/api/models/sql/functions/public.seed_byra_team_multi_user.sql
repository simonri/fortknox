CREATE FUNCTION public.seed_byra_team_multi_user() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NEW.kind = 'byra' THEN
    INSERT INTO public.capability_grants (team_id, capability_key, source, expires_at, metadata)
    VALUES (NEW.id, 'multi_user', 'manual', NULL, jsonb_build_object('reason', 'byra_team_default'))
    ON CONFLICT (company_id, team_id, capability_key, source) DO NOTHING;
  END IF;
  RETURN NEW;
END;
$$;
