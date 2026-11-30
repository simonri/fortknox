CREATE FUNCTION public.guard_deferred_tax_items() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
  IF TG_OP = 'UPDATE' THEN
    RAISE EXCEPTION 'A deferred tax item is never updated: reverse its voucher (storno) and post again'
      USING ERRCODE = '23514';
  END IF;
  -- Tenant teardown removes the items with the verifikat.
  IF current_setting('gnubok.allow_delete', true) = 'true' THEN
    RETURN OLD;
  END IF;
  RAISE EXCEPTION 'Cannot delete a posted deferred tax item (id=%)', OLD.id
    USING ERRCODE = '23514',
          HINT = 'Reverse the voucher (storno). The item is räkenskapsinformation (BFL 7 kap.).';
END;
$$;
