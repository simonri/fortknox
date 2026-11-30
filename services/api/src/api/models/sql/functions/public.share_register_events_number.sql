CREATE FUNCTION public.share_register_events_number() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_avstamning boolean;
  v_setup_completed_at timestamptz;
  v_target public.share_register_events%ROWTYPE;
  v_last integer;
  v_today date := public.stockholm_today();
BEGIN
  SELECT s.is_avstamningsbolag, s.setup_completed_at INTO v_avstamning, v_setup_completed_at
    FROM public.share_register_settings s WHERE s.company_id = NEW.company_id;
  IF coalesce(v_avstamning, false) THEN
    RAISE EXCEPTION 'SHARE_REGISTER_AVSTAMNINGSBOLAG: the central securities depository keeps the aktiebok of an avstämningsbolag'
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.event_date > v_today THEN
    RAISE EXCEPTION 'BOLAGET_DATES_INVALID: an aktiebok entry cannot be dated in the future (%)', NEW.event_date
      USING ERRCODE = 'check_violation';
  END IF;
  IF v_setup_completed_at IS NOT NULL THEN
    -- The register is in use: no more holdings carried over from an earlier
    -- register, and an entry belongs to the day it is made.
    IF NEW.kind = 'ingaende' THEN
      RAISE EXCEPTION 'SHARE_REGISTER_SETUP_COMPLETE: the aktiebok is in use; an opening holding is entered only while it is set up'
        USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.event_date < v_today THEN
      NEW.occurred_on := coalesce(NEW.occurred_on, NEW.event_date);
      NEW.event_date := v_today;
    END IF;
  END IF;
  -- The day of the event is kept only when it is earlier than the entry's day.
  IF NEW.occurred_on IS NOT NULL AND NEW.occurred_on >= NEW.event_date THEN
    NEW.occurred_on := NULL;
  END IF;
  IF NEW.kind = 'rattelse' THEN
    SELECT * INTO v_target FROM public.share_register_events e
     WHERE e.id = NEW.corrects_event_id AND e.company_id = NEW.company_id;
    IF NOT FOUND OR v_target.kind = 'rattelse' THEN
      RAISE EXCEPTION 'SHARE_REGISTER_CORRECTION_INVALID: a rattelse voids one earlier entry that is not itself a rattelse'
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('share_register_events:' || NEW.company_id::text, 0));
  SELECT coalesce(max(e.event_number), 0) INTO v_last
    FROM public.share_register_events e WHERE e.company_id = NEW.company_id;
  -- Under the lock: no entry can get in between this read and the insert.
  IF NEW.based_on_event_number IS NOT NULL AND NEW.based_on_event_number <> v_last THEN
    RAISE EXCEPTION 'SHARE_REGISTER_STALE: the aktiebok has entry % and this entry was checked against entry %', v_last, NEW.based_on_event_number
      USING ERRCODE = 'check_violation';
  END IF;
  NEW.event_number := v_last + 1;
  NEW.created_at := now();
  -- A signed-in caller is the writer, whatever the row says. The service role
  -- (app.current_user_id() NULL: an API key, an approved proposal) names the acting user.
  IF app.current_user_id() IS NOT NULL THEN
    NEW.created_by := app.current_user_id();
  END IF;
  RETURN NEW;
END;
$$;
