CREATE FUNCTION public.franvaro_audit_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  RAISE EXCEPTION 'Frånvaro audit entries cannot be modified or deleted';
END;
$$;
