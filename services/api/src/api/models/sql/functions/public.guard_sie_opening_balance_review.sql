CREATE FUNCTION public.guard_sie_opening_balance_review() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF TG_OP='INSERT' THEN
    IF current_user IN ('anon','authenticated','service_role') AND
      (NEW.opening_balance_review_import_id IS NOT NULL OR NEW.opening_balance_review_token IS NOT NULL OR
       NEW.opening_balance_review_entry_id IS NOT NULL OR NEW.opening_balance_review_reason IS NOT NULL) THEN
      RAISE EXCEPTION 'Opening balance review requires an authorized RPC' USING ERRCODE='42501';
    END IF;
    RETURN NEW;
  END IF;
  IF current_user IN ('anon','authenticated','service_role') AND (
    NEW.opening_balance_review_import_id IS DISTINCT FROM OLD.opening_balance_review_import_id OR
    NEW.opening_balance_review_token IS DISTINCT FROM OLD.opening_balance_review_token OR
    NEW.opening_balance_review_entry_id IS DISTINCT FROM OLD.opening_balance_review_entry_id OR
    NEW.opening_balance_review_reason IS DISTINCT FROM OLD.opening_balance_review_reason) THEN
    RAISE EXCEPTION 'Opening balance review requires an authorized RPC' USING ERRCODE='42501';
  END IF;
  RETURN NEW;
END;
$$;
