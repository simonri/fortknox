CREATE FUNCTION public.collection_forward_credit_note() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_case uuid;
  v_amount numeric;
BEGIN
  -- An issue that failed before its voucher was made puts the credit note
  -- back to draft (the send and mark-sent routes): what was not reported yet
  -- is not reported.
  IF COALESCE(NEW.status, 'draft') IN ('draft', 'cancelled') THEN
    IF TG_OP = 'UPDATE' AND COALESCE(OLD.status, 'draft') NOT IN ('draft', 'cancelled') THEN
      UPDATE public.collection_payment_forwards f
         SET status = 'skipped',
             next_attempt_at = NULL,
             last_error = 'credit_note_withdrawn'
       WHERE f.kind = 'credit_note'
         AND f.credit_invoice_id = NEW.id
         AND f.forwarded_at IS NULL
         AND f.status IN ('pending', 'failed');
    END IF;
    RETURN NULL;
  END IF;
  IF TG_OP = 'UPDATE' AND COALESCE(OLD.status, 'draft') NOT IN ('draft', 'cancelled') THEN
    RETURN NULL;
  END IF;
  v_amount := round(abs(COALESCE(NEW.total, 0)) - abs(COALESCE(NEW.deduction_total, 0)), 2);
  IF v_amount <= 0 THEN
    RETURN NULL;
  END IF;
  v_case := public.collection_forward_case_for_invoice(NEW.company_id, NEW.credited_invoice_id, false);
  IF v_case IS NULL THEN
    RETURN NULL;
  END IF;
  INSERT INTO public.collection_payment_forwards
    (company_id, case_id, kind, credit_invoice_id, amount, payment_date, status)
  VALUES (NEW.company_id, v_case, 'credit_note', NEW.id, v_amount,
          COALESCE(NEW.invoice_date, (now() AT TIME ZONE 'Europe/Stockholm')::date), 'pending')
  -- Issued again after it went back to draft: report it now.
  ON CONFLICT (case_id, credit_invoice_id) WHERE kind = 'credit_note' DO UPDATE
    SET status = 'pending',
        amount = EXCLUDED.amount,
        payment_date = EXCLUDED.payment_date,
        attempts = 0,
        next_attempt_at = NULL,
        request_amount = NULL,
        last_error = NULL
    WHERE collection_payment_forwards.status = 'skipped'
      AND collection_payment_forwards.forwarded_at IS NULL;
  RETURN NULL;
END;
$$;
