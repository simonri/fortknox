CREATE FUNCTION public.enforce_company_writer_role_via_parent() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $_$
DECLARE
  v_row jsonb;
  v_fk uuid;
  v_company uuid;
BEGIN
  IF NOT public.jwt_caller_is_end_user() OR pg_trigger_depth() > 1 THEN
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
  END IF;

  IF TG_OP = 'DELETE' THEN
    v_row := to_jsonb(OLD);
  ELSE
    v_row := to_jsonb(NEW);
  END IF;
  v_fk := (v_row ->> TG_ARGV[1])::uuid;

  IF v_fk IS NOT NULL THEN
    EXECUTE format('SELECT company_id FROM public.%I WHERE id = $1', TG_ARGV[0])
      INTO v_company USING v_fk;
    IF v_company IS NOT NULL AND NOT public.caller_can_write_company(v_company) THEN
      RAISE EXCEPTION 'row-level security: no write access to company % for % on %', v_company, TG_OP, TG_TABLE_NAME
        USING ERRCODE = '42501';
    END IF;
  END IF;

  IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
  RETURN NEW;
END;
$_$;
