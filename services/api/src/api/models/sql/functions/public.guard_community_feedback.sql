CREATE FUNCTION public.guard_community_feedback() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public', 'pg_temp'
    AS $$
BEGIN
  IF TG_OP = 'UPDATE' AND ROW(NEW.atom_id, NEW.user_id) IS DISTINCT FROM ROW(OLD.atom_id, OLD.user_id) THEN
    RAISE EXCEPTION 'Feedback stays on its item and its person' USING ERRCODE = '42501';
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM public.agent_atom_registry a
    WHERE a.id = NEW.atom_id AND a.tier = 'community' AND a.is_active AND a.mcp_exposed AND a.parent_atom_id IS NULL
  ) THEN
    RAISE EXCEPTION 'Only live community items can be voted on' USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END;
$$;
