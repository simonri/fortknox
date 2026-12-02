CREATE FUNCTION public.corporate_decisions_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_meeting_id uuid;
  v_company uuid;
  v_status text;
  v_signing uuid;
BEGIN
  IF pg_trigger_depth() > 1 OR current_setting('gnubok.allow_delete', true) = 'true' THEN
    IF TG_OP = 'DELETE' THEN
      RETURN OLD;
    END IF;
    RETURN NEW;
  END IF;

  IF TG_OP = 'DELETE' THEN
    v_meeting_id := OLD.meeting_id;
  ELSE
    v_meeting_id := NEW.meeting_id;
  END IF;
  SELECT company_id, status, signing_request_id INTO v_company, v_status, v_signing
    FROM public.corporate_meetings WHERE id = v_meeting_id;
  IF TG_OP <> 'DELETE' THEN
    IF v_company IS DISTINCT FROM NEW.company_id THEN
      RAISE EXCEPTION 'CORPORATE_MEETING_NOT_FOUND: the decision belongs to a meeting of another company' USING ERRCODE = '42501';
    END IF;
  END IF;
  IF v_status = 'signed' OR v_signing IS NOT NULL THEN
    RAISE EXCEPTION 'CORPORATE_MEETING_LOCKED: the decisions of signed minutes never change' USING ERRCODE = '55000';
  END IF;
  IF TG_OP = 'UPDATE' THEN
    IF NEW.meeting_id <> OLD.meeting_id OR NEW.company_id <> OLD.company_id
       OR NEW.created_by IS DISTINCT FROM OLD.created_by OR NEW.created_at <> OLD.created_at THEN
      RAISE EXCEPTION 'CORPORATE_MEETING_LOCKED: a decision stays on its meeting' USING ERRCODE = '55000';
    END IF;
  END IF;
  IF TG_OP = 'DELETE' THEN
    RETURN OLD;
  END IF;
  RETURN NEW;
END;
$$;
