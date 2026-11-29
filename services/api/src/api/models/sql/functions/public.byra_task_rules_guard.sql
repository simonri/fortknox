CREATE FUNCTION public.byra_task_rules_guard() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP = 'UPDATE' THEN
    -- An account's hard delete sets its columns to NULL (ON DELETE SET NULL),
    -- on an ended rule too. Outside a session that alone is let through.
    IF app.current_user_id() IS NULL
       AND ROW(NEW.team_id, NEW.company_id, NEW.title, NEW.note, NEW.cadence, NEW.weekday, NEW.month_day,
               NEW.starts_on, NEW.ended_on, NEW.created_at)
           IS NOT DISTINCT FROM
           ROW(OLD.team_id, OLD.company_id, OLD.title, OLD.note, OLD.cadence, OLD.weekday, OLD.month_day,
               OLD.starts_on, OLD.ended_on, OLD.created_at)
       AND (NEW.created_by IS NULL OR NEW.created_by IS NOT DISTINCT FROM OLD.created_by)
       AND (NEW.assignee_user_id IS NULL OR NEW.assignee_user_id IS NOT DISTINCT FROM OLD.assignee_user_id) THEN
      RETURN NEW;
    END IF;
    IF OLD.ended_on IS NOT NULL THEN
      RAISE EXCEPTION 'byra_task_rules: an ended rule takes no change'
        USING ERRCODE = '22023';
    END IF;
    IF NEW.team_id IS DISTINCT FROM OLD.team_id
       OR NEW.company_id IS DISTINCT FROM OLD.company_id
       OR NEW.cadence IS DISTINCT FROM OLD.cadence
       OR NEW.weekday IS DISTINCT FROM OLD.weekday
       OR NEW.month_day IS DISTINCT FROM OLD.month_day
       OR NEW.starts_on IS DISTINCT FROM OLD.starts_on
       OR NEW.created_by IS DISTINCT FROM OLD.created_by
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
      RAISE EXCEPTION 'byra_task_rules: the team, client, schedule and start of a rule never change; a new schedule is a new rule'
        USING ERRCODE = '22023';
    END IF;
    -- A rule ends on the day it is ended, whatever date the writer sent.
    IF NEW.ended_on IS NOT NULL THEN
      NEW.ended_on := GREATEST(public.stockholm_today(), NEW.starts_on);
    END IF;
    NEW.updated_at := now();
  ELSE
    IF app.current_user_id() IS NOT NULL THEN
      IF NOT EXISTS (
        SELECT 1 FROM public.byra_task_clients(true) r
        WHERE r.team_id = NEW.team_id AND r.company_id = NEW.company_id
      ) THEN
        RAISE EXCEPTION 'new row violates row-level security policy for table "byra_task_rules"'
          USING ERRCODE = '42501';
      END IF;
      -- Written from a session: it starts today, in force, created by the caller.
      NEW.starts_on := public.stockholm_today();
      NEW.ended_on := NULL;
      NEW.created_by := app.current_user_id();
    END IF;
    IF NOT EXISTS (
      SELECT 1
      FROM public.companies c
      JOIN public.teams t ON t.id = c.team_id AND t.kind = 'byra'
      WHERE c.id = NEW.company_id
        AND c.team_id = NEW.team_id
        AND c.archived_at IS NULL
    ) THEN
      RAISE EXCEPTION 'byra_task_rules: the company is not a client of this byrå team'
        USING ERRCODE = '22023';
    END IF;
    NEW.created_at := now();
    NEW.updated_at := now();
  END IF;

  IF NEW.assignee_user_id IS NOT NULL
     AND (TG_OP = 'INSERT' OR NEW.assignee_user_id IS DISTINCT FROM OLD.assignee_user_id)
     AND NOT EXISTS (
       SELECT 1
       FROM public.team_members tm
       JOIN public.company_members cm
         ON cm.user_id = tm.user_id AND cm.company_id = NEW.company_id AND cm.role NOT IN ('invoicer', 'viewer')
       WHERE tm.team_id = NEW.team_id
         AND tm.user_id = NEW.assignee_user_id
     ) THEN
    RAISE EXCEPTION 'byra_task_rules: the owner is not a member of the team who can write for this client'
      USING ERRCODE = '22023';
  END IF;

  RETURN NEW;
END;
$$;
