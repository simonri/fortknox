CREATE FUNCTION public.enforce_pending_operations_input_frozen() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF NEW.params IS DISTINCT FROM OLD.params THEN
    RAISE EXCEPTION
      'pending_operations.params is frozen after insert (BFL 7 kap. underlag-immutability)'
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.operation_type IS DISTINCT FROM OLD.operation_type THEN
    RAISE EXCEPTION
      'pending_operations.operation_type is frozen after insert'
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.preview_data IS DISTINCT FROM OLD.preview_data THEN
    RAISE EXCEPTION
      'pending_operations.preview_data is frozen after insert'
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.operation_number IS DISTINCT FROM OLD.operation_number THEN
    RAISE EXCEPTION
      'pending_operations.operation_number is frozen after insert'
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END;
$$;
