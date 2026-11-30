CREATE FUNCTION public.retain_sie_undo_reversal() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF EXISTS (
    SELECT 1
      FROM public.sie_imports si
     WHERE si.id = OLD.import_batch_id
       AND si.company_id = OLD.company_id
       AND (si.job_state IN ('undoing', 'undone') OR si.status IN ('undone', 'replaced'))
  ) THEN
    RAISE EXCEPTION 'Voucher of an undone SIE import cannot be restored; its storno must stay';
  END IF;
  RETURN NEW;
END;
$$;
