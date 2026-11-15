CREATE FUNCTION public.block_migration_reset_source_vat_state_mutation() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_old_company_id uuid;
  v_new_company_id uuid;
  v_old_is_authority_state boolean := false;
  v_new_is_authority_state boolean := false;
BEGIN
  IF TG_OP IN ('UPDATE', 'DELETE') THEN
    v_old_company_id := OLD.company_id;
    v_old_is_authority_state :=
      OLD.extension_id = 'skatteverket'
      AND (
        OLD.key LIKE 'submission\_%' ESCAPE '\'
        OR OLD.key LIKE 'agi\_submission\_%' ESCAPE '\'
      );
  END IF;

  IF TG_OP IN ('INSERT', 'UPDATE') THEN
    v_new_company_id := NEW.company_id;
    v_new_is_authority_state :=
      NEW.extension_id = 'skatteverket'
      AND (
        NEW.key LIKE 'submission\_%' ESCAPE '\'
        OR NEW.key LIKE 'agi\_submission\_%' ESCAPE '\'
      );
  END IF;

  IF (v_old_is_authority_state AND EXISTS (
        SELECT 1
        FROM public.company_migration_resets
        WHERE source_company_id = v_old_company_id
      ))
     OR (v_new_is_authority_state AND EXISTS (
        SELECT 1
        FROM public.company_migration_resets
        WHERE source_company_id = v_new_company_id
      )) THEN
    RAISE EXCEPTION 'Archived migration reset source authority workflow state is immutable';
  END IF;

  IF TG_OP = 'DELETE' THEN
    RETURN OLD;
  END IF;
  RETURN NEW;
END;
$$;
