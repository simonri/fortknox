CREATE FUNCTION public.byra_task_completions_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_team_id uuid;
  v_company_id uuid;
BEGIN
  SELECT r.team_id, r.company_id INTO v_team_id, v_company_id
  FROM public.byra_task_rules r
  WHERE r.id = NEW.rule_id;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'byra_task_completions: no such rule'
      USING ERRCODE = '23503';
  END IF;
  NEW.team_id := v_team_id;
  NEW.company_id := v_company_id;
  -- Who and when are the caller's and now: a tick is never written for someone else.
  NEW.done_by := COALESCE(app.current_user_id(), NEW.done_by);
  NEW.done_at := now();
  RETURN NEW;
END;
$$;
