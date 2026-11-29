CREATE FUNCTION public.assign_pending_operation_number() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
  IF NEW.company_id IS NULL THEN
    RETURN NEW;
  END IF;
  INSERT INTO public.pending_operation_sequences AS s (company_id, last_number)
  VALUES (NEW.company_id, 1)
  ON CONFLICT (company_id) DO UPDATE SET last_number = s.last_number + 1
  RETURNING s.last_number INTO NEW.operation_number;
  RETURN NEW;
END;
$$;
