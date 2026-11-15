CREATE FUNCTION public.company_migration_reset_audit_immutable() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  RAISE EXCEPTION 'Company migration reset audit entries cannot be modified or deleted';
END;
$$;
