CREATE FUNCTION public.sync_company_suggestion_decision() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  IF NEW.status = 'committed' THEN
    UPDATE public.company_suggestions
       SET state = 'accepted', decided_at = now(), snoozed_until = NULL
     WHERE pending_operation_id = NEW.id AND state = 'open';
  ELSIF NEW.status = 'rejected'
        AND lower(btrim(coalesce(NEW.rejection_reason, ''))) IN ('visa aldrig', 'never') THEN
    UPDATE public.company_suggestions
       SET state = 'declined', decided_at = now(), snoozed_until = NULL
     WHERE pending_operation_id = NEW.id AND state = 'open';
  ELSIF NEW.status IN ('rejected', 'failed_partial', 'unknown') THEN
    UPDATE public.company_suggestions
       SET state = 'snoozed', decided_at = now(), snoozed_until = now() + interval '30 days'
     WHERE pending_operation_id = NEW.id AND state = 'open';
  END IF;
  RETURN NULL;
END;
$$;
