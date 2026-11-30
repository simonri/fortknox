CREATE FUNCTION public.guard_voucher_sequence_writer() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  -- Numbering functions (SECURITY DEFINER) and foreign key cascades run as
  -- the owner; a direct write from the Data API does not.
  IF current_user IN ('anon', 'authenticated', 'service_role') THEN
    RAISE EXCEPTION 'VOUCHER_SEQUENCE_GUARDED: voucher numbers are assigned by commit_journal_entry and the numbering functions, never written directly'
      USING ERRCODE = '42501';
  END IF;
  IF TG_OP = 'DELETE' THEN
    RETURN OLD;
  END IF;
  RETURN NEW;
END;
$$;
