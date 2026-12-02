CREATE FUNCTION public.block_delete_collected_payment() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $$
BEGIN
  IF OLD.source IS DISTINCT FROM 'collections' THEN
    RETURN OLD;
  END IF;
  -- The collections rebook service reopens and re-settles the invoice in the
  -- same transaction.
  IF current_setting('gnubok.collections_rebook', true) = 'true' THEN
    RETURN OLD;
  END IF;
  -- The row of a failed settlement: its voucher was cancelled as an orphan,
  -- so nothing in the books rests on the row.
  IF OLD.journal_entry_id IS NOT NULL AND EXISTS (
       SELECT 1 FROM public.journal_entries je
        WHERE je.id = OLD.journal_entry_id
          AND je.company_id = OLD.company_id
          AND je.status = 'cancelled') THEN
    RETURN OLD;
  END IF;
  -- The sandbox teardown: flag set, running as its owner, and the row's
  -- company still marked as a sandbox.
  IF current_setting('gnubok.sandbox_cleanup', true) = 'true'
     AND current_user = (SELECT pg_catalog.pg_get_userbyid(p.proowner) FROM pg_catalog.pg_proc p
          WHERE p.oid = 'public.cleanup_sandbox_user(uuid)'::pg_catalog.regprocedure)
     AND (SELECT pg_catalog.bool_and(cs.is_sandbox IS TRUE) FROM public.company_settings cs
          WHERE cs.company_id = OLD.company_id) IS TRUE THEN
    RETURN OLD;
  END IF;
  RAISE EXCEPTION 'COLLECTED_PAYMENT_DELETE_BLOCKED: a payment the collections provider collected cannot be removed; rebook it through the collections settlement instead'
    USING ERRCODE = 'restrict_violation';
END;
$$;
