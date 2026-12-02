CREATE FUNCTION public.guard_depreciation_schedule_components() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_posted boolean;
BEGIN
  IF TG_OP = 'UPDATE' THEN
    RAISE EXCEPTION 'A component split row is never updated: the posting RPC replaces an unposted schedule''s rows'
      USING ERRCODE = '23514';
  END IF;

  -- Tenant teardown removes the row together with the verifikat.
  IF current_setting('gnubok.allow_delete', true) = 'true' THEN
    RETURN OLD;
  END IF;

  SELECT ds.journal_entry_id IS NOT NULL
    INTO v_posted
    FROM public.depreciation_schedules ds
   WHERE ds.id = OLD.schedule_id;

  -- The schedule is already gone (a cascade from an unposted schedule, which
  -- block_posted_depreciation_schedule_delete let through), or it is an
  -- unposted proposal the posting RPC is about to post again.
  IF v_posted IS DISTINCT FROM true THEN
    RETURN OLD;
  END IF;

  RAISE EXCEPTION 'Cannot delete the component split of a posted depreciation schedule (id=%)', OLD.schedule_id
    USING ERRCODE = '23514',
          HINT = 'Reverse the depreciation voucher (storno). The split is räkenskapsinformation (BFL 7 kap.).';
END;
$$;
