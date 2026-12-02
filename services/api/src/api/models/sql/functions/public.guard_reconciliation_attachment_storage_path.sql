CREATE FUNCTION public.guard_reconciliation_attachment_storage_path() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO ''
    AS $_$
BEGIN
  IF NOT public.jwt_caller_is_end_user() THEN
    RETURN NEW;
  END IF;

  IF NEW.storage_bucket = 'documents'
     AND NEW.storage_path !~ '[[:cntrl:]\\%?#]'
     AND NEW.storage_path !~ '(^|/)(\.{1,2})?(/|$)'
     AND starts_with(NEW.storage_path, 'documents/' || NEW.company_id::text || '/') THEN
    RETURN NEW;
  END IF;

  RAISE EXCEPTION 'storage_path must be a file in the company''s own folder of the documents bucket'
    USING ERRCODE = '42501';
END;
$_$;
