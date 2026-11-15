CREATE FUNCTION public.hide_withdrawn_community_item() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
BEGIN
  UPDATE public.agent_atom_registry a
     SET mcp_exposed = false,
         trigger_signals = (a.trigger_signals - 'approved_sha') || jsonb_build_object('withdrawn_at', now()),
         updated_at = now()
   WHERE a.tier = 'community' AND a.parent_atom_id IS NULL
     AND (a.id = OLD.published_atom_id OR a.trigger_signals->>'submission' = OLD.id::text);
  RETURN NULL;
END;
$$;
