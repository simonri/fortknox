CREATE FUNCTION public.skatteverket_audit_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  RAISE EXCEPTION 'Skatteverket audit log entries cannot be modified or deleted';
END;
$$;
