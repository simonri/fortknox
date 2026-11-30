CREATE FUNCTION public.share_classes_note_change() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_parts text[] := '{}'::text[];
  v_avstamning boolean;
  v_text text;
BEGIN
  IF NEW.code IS DISTINCT FROM OLD.code THEN
    v_parts := v_parts || format('beteckningen ändrad från %s till %s', OLD.code, NEW.code);
  END IF;
  IF NEW.votes_per_share IS DISTINCT FROM OLD.votes_per_share THEN
    v_parts := v_parts || format('röstvärdet ändrat från %s till %s',
      replace(trim_scale(OLD.votes_per_share)::text, '.', ','), replace(trim_scale(NEW.votes_per_share)::text, '.', ','));
  END IF;
  IF NEW.forbehall_samtycke IS DISTINCT FROM OLD.forbehall_samtycke THEN
    v_parts := v_parts || ('samtyckesförbehåll (4 kap. 8 § ABL) ' || CASE WHEN NEW.forbehall_samtycke THEN 'infört' ELSE 'borttaget' END);
  END IF;
  IF NEW.forbehall_forkop IS DISTINCT FROM OLD.forbehall_forkop THEN
    v_parts := v_parts || ('förköpsförbehåll (4 kap. 18 § ABL) ' || CASE WHEN NEW.forbehall_forkop THEN 'infört' ELSE 'borttaget' END);
  END IF;
  IF NEW.forbehall_hembud IS DISTINCT FROM OLD.forbehall_hembud THEN
    v_parts := v_parts || ('hembudsförbehåll (4 kap. 27 § ABL) ' || CASE WHEN NEW.forbehall_hembud THEN 'infört' ELSE 'borttaget' END);
  END IF;
  IF NEW.forbehall_omvandling IS DISTINCT FROM OLD.forbehall_omvandling THEN
    v_parts := v_parts || ('omvandlingsförbehåll (4 kap. 6 § ABL) ' || CASE WHEN NEW.forbehall_omvandling THEN 'infört' ELSE 'borttaget' END);
  END IF;
  IF NEW.forbehall_inlosen IS DISTINCT FROM OLD.forbehall_inlosen THEN
    v_parts := v_parts || ('inlösenförbehåll (20 kap. 31 § ABL) ' || CASE WHEN NEW.forbehall_inlosen THEN 'infört' ELSE 'borttaget' END);
  END IF;
  IF NEW.forbehall_text IS DISTINCT FROM OLD.forbehall_text THEN
    v_parts := v_parts || 'förbehållets lydelse ändrad'::text;
  END IF;
  IF cardinality(v_parts) = 0 THEN
    RETURN NULL;
  END IF;
  -- A class set up before the first entry needs no note: there is no share
  -- of it yet. An avstämningsbolag's register is not kept here.
  IF NOT EXISTS (SELECT 1 FROM public.share_register_events e WHERE e.company_id = NEW.company_id) THEN
    RETURN NULL;
  END IF;
  SELECT s.is_avstamningsbolag INTO v_avstamning
    FROM public.share_register_settings s WHERE s.company_id = NEW.company_id;
  IF coalesce(v_avstamning, false) THEN
    RETURN NULL;
  END IF;
  v_text := format('Aktieslag %s: %s.', NEW.code, array_to_string(v_parts, '; '));
  INSERT INTO public.share_register_events (company_id, event_date, kind, note, created_by)
  VALUES (NEW.company_id, public.stockholm_today(), 'anteckning', left(v_text, 2000), app.current_user_id());
  RETURN NULL;
END;
$$;
