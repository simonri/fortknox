CREATE FUNCTION public.collection_forward_credit_note_deleted() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
BEGIN
  UPDATE public.collection_payment_forwards f
     SET status = 'skipped',
         next_attempt_at = NULL,
         last_error = 'credit_note_removed'
   WHERE f.kind = 'credit_note'
     AND f.credit_invoice_id = OLD.id
     AND f.forwarded_at IS NULL
     AND f.status IN ('pending', 'failed');
  RETURN NULL;
END;
$$;
