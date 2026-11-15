CREATE FUNCTION public.enforce_company_writer_role() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_company uuid;
BEGIN
  IF NOT public.jwt_caller_is_end_user() OR pg_trigger_depth() > 1 THEN
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
  END IF;

  IF TG_OP = 'DELETE' THEN
    v_company := OLD.company_id;
  ELSE
    v_company := NEW.company_id;
  END IF;

  IF v_company IS NOT NULL AND NOT public.caller_can_write_company(v_company) THEN
    RAISE EXCEPTION 'row-level security: no write access to company % for % on %', v_company, TG_OP, TG_TABLE_NAME
      USING ERRCODE = '42501';
  END IF;

  IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
  RETURN NEW;
END;
$$;
