CREATE FUNCTION public.guard_document_storage_path() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $_$
BEGIN
  IF NOT public.jwt_caller_is_end_user() THEN
    RETURN NEW;
  END IF;

  IF TG_OP = 'UPDATE'
     AND NEW.storage_path IS NOT DISTINCT FROM OLD.storage_path
     AND NEW.company_id IS NOT DISTINCT FROM OLD.company_id THEN
    RETURN NEW;
  END IF;

  IF NEW.storage_path !~ '[[:cntrl:]\\%?#]'
     AND NEW.storage_path !~ '(^|/)(\.{1,2})?(/|$)'
     AND (
       starts_with(NEW.storage_path, 'documents/' || NEW.company_id::text || '/')
       OR EXISTS (
         SELECT 1
         FROM public.document_attachments d
         WHERE d.company_id = NEW.company_id
           AND d.storage_path = NEW.storage_path
           AND d.id IS DISTINCT FROM NEW.id
       )
     ) THEN
    RETURN NEW;
  END IF;

  RAISE EXCEPTION 'storage_path must be a file of the document''s own company'
    USING ERRCODE = '42501';
END;
$_$;
