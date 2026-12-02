CREATE FUNCTION public.share_register_settings_setup_note() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NEW.setup_completed_at IS NULL THEN
    RETURN NULL;
  END IF;
  IF TG_OP = 'UPDATE' AND OLD.setup_completed_at IS NOT NULL THEN
    RETURN NULL;
  END IF;
  INSERT INTO public.share_register_events (company_id, event_date, kind, note, created_by)
  VALUES (
    NEW.company_id,
    public.stockholm_today(),
    'anteckning',
    'Aktieboken är upplagd: bolagets samtliga aktier är införda. Härefter dateras varje anteckning den dag den förs in. En aktiebok som fördes tidigare ska bevaras i minst tio år (5 kap. 3 § ABL).',
    NEW.setup_completed_by
  );
  RETURN NULL;
END;
$$;
