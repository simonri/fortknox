CREATE FUNCTION public.document_integrity_check_immutable() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  RAISE EXCEPTION 'Document integrity check entries cannot be modified or deleted';
END;
$$;
