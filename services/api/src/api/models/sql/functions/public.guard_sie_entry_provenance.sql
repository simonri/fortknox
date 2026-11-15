CREATE FUNCTION public.guard_sie_entry_provenance() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NEW.source_type = 'import' AND NEW.import_batch_id IS NULL AND
    (TG_OP = 'INSERT' OR OLD.source_type IS DISTINCT FROM 'import') THEN
    RAISE EXCEPTION 'SIE imports require a durable batch identity' USING ERRCODE = '23514';
  END IF;
  IF TG_OP = 'UPDATE' AND (NEW.import_batch_id IS DISTINCT FROM OLD.import_batch_id OR
      NEW.source_ordinal IS DISTINCT FROM OLD.source_ordinal OR
      NEW.source_content_hash IS DISTINCT FROM OLD.source_content_hash) THEN
    RAISE EXCEPTION 'SIE entry provenance is immutable' USING ERRCODE = '23514';
  END IF;
  IF TG_OP = 'INSERT' AND NEW.import_batch_id IS NOT NULL AND
     current_user IN ('anon','authenticated','service_role') THEN
    RAISE EXCEPTION 'SIE entry provenance requires the import engine' USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END;
$$;
