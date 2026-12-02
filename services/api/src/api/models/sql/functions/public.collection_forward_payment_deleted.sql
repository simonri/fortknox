CREATE FUNCTION public.collection_forward_payment_deleted() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  UPDATE public.collection_payment_forwards f
     SET status = CASE WHEN f.status = 'forwarded' THEN 'revert_pending' ELSE 'skipped' END,
         attempts = CASE WHEN f.status = 'forwarded' THEN 0 ELSE f.attempts END,
         next_attempt_at = NULL,
         last_error = CASE WHEN f.status = 'forwarded' THEN NULL ELSE 'payment_removed' END
   WHERE f.kind = 'payment'
     AND f.invoice_payment_id = OLD.id
     AND (f.status IN ('pending', 'forwarded') OR (f.status = 'failed' AND f.forwarded_at IS NULL));
  RETURN NULL;
END;
$$;
