CREATE FUNCTION public.collection_forward_case_failed() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  UPDATE public.collection_payment_forwards f
     SET status = 'skipped',
         next_attempt_at = NULL,
         lease_until = NULL,
         lease_token = NULL,
         last_error = 'case_submission_failed'
   WHERE f.case_id = NEW.id
     AND f.status = 'pending';
  RETURN NULL;
END;
$$;
