CREATE FUNCTION public.retain_sie_batch_entry() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF OLD.import_batch_id IS NOT NULL THEN
    IF current_setting('gnubok.sandbox_cleanup', true) = 'true'
      AND current_user = (SELECT pg_get_userbyid(proowner) FROM pg_proc
        WHERE oid = 'public.cleanup_sandbox_user(uuid)'::regprocedure)
      AND (SELECT bool_and(cs.is_sandbox IS TRUE) FROM public.company_settings cs
        WHERE cs.company_id = OLD.company_id) IS TRUE THEN RETURN OLD; END IF;
    -- support_remove_undone_sie_import (crm#1954): a reversed verifikat of
    -- the one undone import it names. Fortknox ports the function to Python
    -- (api.bookkeeping.support_sie_removal), which sets the flag through
    -- sanctioned() around its one DELETE.
    IF coalesce(current_setting('gnubok.support_sie_removal', true), '') <> '' THEN
      IF current_setting('gnubok.support_sie_removal', true) = OLD.import_batch_id::text
        AND OLD.status = 'reversed'
      THEN RETURN OLD; END IF;
    END IF;
    RAISE EXCEPTION 'SIE batch entries cannot be deleted; use batch storno' USING ERRCODE = '55000';
  END IF;
  RETURN OLD;
END;
$$;
