CREATE FUNCTION public.guard_kontantmetod_carry_delete() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM public.kontantmetod_cutoff_entries k
    WHERE k.journal_entry_id = OLD.id
      AND k.kind IN ('receivable_invoice', 'payable_invoice')
  ) THEN
    RETURN OLD;
  END IF;

  IF current_setting('gnubok.sandbox_cleanup', true) = 'true'
     AND (SELECT bool_and(cs.is_sandbox IS TRUE) FROM public.company_settings cs
          WHERE cs.company_id = OLD.company_id) IS TRUE THEN
    RETURN OLD;
  END IF;

  RAISE EXCEPTION 'KONTANTMETOD_CARRY_DELETE_REFUSED'
    USING ERRCODE = '55000',
          DETAIL = format('verifikat %s is a posted kontantmetod year-end carry', OLD.id),
          HINT = 'Storno the carry on its own date instead of deleting it.';
END;
$$;
