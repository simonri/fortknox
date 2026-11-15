CREATE FUNCTION public.enforce_team_kind_ops_only() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF NEW.kind IS DISTINCT FROM OLD.kind AND app.current_user_id() IS NOT NULL THEN
    RAISE EXCEPTION
      'teams.kind is ops-managed; rename is allowed but kind changes require the service role'
      USING ERRCODE = '42501';
  END IF;

  RETURN NEW;
END;
$$;
