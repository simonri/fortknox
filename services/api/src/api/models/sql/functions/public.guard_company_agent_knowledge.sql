CREATE FUNCTION public.guard_company_agent_knowledge() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public', 'pg_temp'
    AS $$
BEGIN
  IF NEW.atom_id IS NOT NULL AND NEW.included AND NOT EXISTS (
    SELECT 1 FROM public.agent_atom_registry a
    WHERE a.id = NEW.atom_id AND a.is_active AND a.mcp_exposed AND a.parent_atom_id IS NULL
  ) THEN
    RAISE EXCEPTION 'Knowledge pack is unavailable' USING ERRCODE = '23514';
  END IF;
  IF NEW.own_skill_id IS NOT NULL THEN
    IF NOT NEW.included THEN
      RAISE EXCEPTION 'Own knowledge is never a default, so it cannot be taken away' USING ERRCODE = '23514';
    END IF;
    -- The company's own (or its team's), knowledge, added by a person and not withdrawn.
    IF NOT EXISTS (
      SELECT 1 FROM public.company_skills cs
      WHERE cs.id = NEW.own_skill_id AND cs.kind = 'rules' AND cs.draft IS NOT TRUE
        AND cs.share_status <> 'withdrawn' AND cs.atom_id IS NULL
        AND (cs.company_id = NEW.company_id
          OR cs.team_id = (SELECT c.team_id FROM public.companies c WHERE c.id = NEW.company_id))
    ) THEN
      RAISE EXCEPTION 'Own knowledge is unavailable' USING ERRCODE = '23514';
    END IF;
  END IF;
  IF TG_OP = 'UPDATE' AND ROW(NEW.company_id, NEW.agent_id, NEW.atom_id, NEW.own_skill_id) IS DISTINCT FROM ROW(OLD.company_id, OLD.agent_id, OLD.atom_id, OLD.own_skill_id) THEN
    RAISE EXCEPTION 'A knowledge choice changes only whether it is included' USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END;
$$;
