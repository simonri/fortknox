CREATE FUNCTION public.guard_asset_value_adjustments() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
  IF TG_OP = 'UPDATE' THEN
    RAISE EXCEPTION 'A value adjustment is never updated: reverse its voucher (storno)'
      USING ERRCODE = '23514';
  END IF;
  -- Tenant teardown removes the register with the verifikat.
  IF current_setting('gnubok.allow_delete', true) = 'true' THEN
    RETURN OLD;
  END IF;
  RAISE EXCEPTION 'Cannot delete a posted value adjustment (id=%)', OLD.id
    USING ERRCODE = '23514',
          HINT = 'Reverse the voucher (storno). The row is räkenskapsinformation (BFL 7 kap.).';
END;
$$;
