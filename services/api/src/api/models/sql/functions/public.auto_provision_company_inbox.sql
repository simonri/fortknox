CREATE FUNCTION public.auto_provision_company_inbox() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $_$
DECLARE
  v_local_part text;
  v_slug_seed text;
BEGIN
  v_local_part := public.generate_inbox_local_part(NEW.name);
  v_slug_seed := regexp_replace(v_local_part, '-[^-]+$', '');

  INSERT INTO public.company_inboxes (company_id, local_part, slug_seed, status)
  VALUES (NEW.id, v_local_part, v_slug_seed, 'active');

  RETURN NEW;
END;
$_$;
