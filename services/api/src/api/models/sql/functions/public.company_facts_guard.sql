CREATE FUNCTION public.company_facts_guard() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF current_setting('gnubok.sandbox_cleanup', true) = 'true'
       AND current_user = (SELECT pg_get_userbyid(p.proowner) FROM pg_proc p
            WHERE p.oid = 'public.cleanup_sandbox_user(uuid)'::regprocedure)
       AND (SELECT bool_and(cs.is_sandbox IS TRUE) FROM public.company_settings cs
            WHERE cs.company_id = OLD.company_id) IS TRUE THEN
      RETURN OLD;
    END IF;
    RAISE EXCEPTION 'company_facts rows are never deleted; deprecate or supersede instead' USING ERRCODE = 'restrict_violation';
  END IF;
  IF NEW.id <> OLD.id OR NEW.company_id <> OLD.company_id OR NEW.subject_kind <> OLD.subject_kind OR NEW.subject_id <> OLD.subject_id
     OR NEW.predicate <> OLD.predicate OR NEW.value <> OLD.value OR NEW.value_text <> OLD.value_text
     OR NEW.valid_from IS DISTINCT FROM OLD.valid_from OR NEW.valid_to IS DISTINCT FROM OLD.valid_to
     OR NEW.sys_from <> OLD.sys_from OR NEW.supersedes_id IS DISTINCT FROM OLD.supersedes_id
     OR NEW.source_kind <> OLD.source_kind OR NEW.source_document_id IS DISTINCT FROM OLD.source_document_id
     OR NEW.source_extraction_id IS DISTINCT FROM OLD.source_extraction_id OR NEW.created_at <> OLD.created_at
     OR NEW.asserted_by_agent_id IS DISTINCT FROM OLD.asserted_by_agent_id THEN
    RAISE EXCEPTION 'company_facts rows are immutable apart from closing, deprecating, confirming and adding evidence' USING ERRCODE = 'restrict_violation';
  END IF;
  IF OLD.sys_to IS NOT NULL AND NEW.sys_to IS DISTINCT FROM OLD.sys_to THEN
    RAISE EXCEPTION 'a closed fact stays closed' USING ERRCODE = 'restrict_violation';
  END IF;
  IF OLD.rank = 'deprecated' AND NEW.rank <> 'deprecated' THEN
    RAISE EXCEPTION 'a deprecated fact stays deprecated; record a new one' USING ERRCODE = 'restrict_violation';
  END IF;
  IF OLD.status = 'confirmed' AND NEW.status <> 'confirmed' THEN
    RAISE EXCEPTION 'a confirmed fact cannot go back to proposed' USING ERRCODE = 'restrict_violation';
  END IF;
  RETURN NEW;
END;
$$;
