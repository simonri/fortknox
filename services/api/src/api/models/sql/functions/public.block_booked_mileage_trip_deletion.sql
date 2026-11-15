CREATE FUNCTION public.block_booked_mileage_trip_deletion() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF OLD.status = 'booked' THEN
    IF current_setting('gnubok.sandbox_cleanup', true) = 'true'
       AND (SELECT bool_and(cs.is_sandbox IS TRUE) FROM public.company_settings cs
            WHERE cs.company_id = OLD.company_id) IS TRUE THEN
      RETURN OLD;
    END IF;
    RAISE EXCEPTION 'Cannot delete a booked mileage trip: it is retained as underlag (BFL). Reverse the verifikat first.'
      USING ERRCODE = 'P0001';
  END IF;
  RETURN OLD;
END;
$$;
