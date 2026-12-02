CREATE FUNCTION public.guard_contract_revenue_bookings() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
  IF TG_OP = 'UPDATE' THEN
    RAISE EXCEPTION 'A contract revenue booking is never updated: reverse its verifikat (storno) and book again'
      USING ERRCODE = '23514';
  END IF;
  -- The destructive paths remove the booking with its verifikat.
  IF current_setting('gnubok.allow_delete', true) = 'true' THEN
    RETURN OLD;
  END IF;
  RAISE EXCEPTION 'Cannot delete a posted contract revenue booking (id=%)', OLD.id
    USING ERRCODE = '23514',
          HINT = 'Reverse the verifikat (storno). The booking is räkenskapsinformation (BFL 7 kap.).';
END;
$$;
