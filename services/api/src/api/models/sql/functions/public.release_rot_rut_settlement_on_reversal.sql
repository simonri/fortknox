CREATE FUNCTION public.release_rot_rut_settlement_on_reversal() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  UPDATE public.rot_rut_payout_requests
  SET settlement_journal_entry_id = NULL
  WHERE company_id = NEW.company_id
    AND settlement_journal_entry_id = NEW.id;
  RETURN NULL;
END;
$$;
