CREATE FUNCTION public.enforce_payment_order_batch_lifecycle() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_allowed text[];
BEGIN
  IF NEW.id IS DISTINCT FROM OLD.id
     OR NEW.company_id IS DISTINCT FROM OLD.company_id
     OR NEW.user_id IS DISTINCT FROM OLD.user_id
     OR NEW.provider IS DISTINCT FROM OLD.provider
     OR NEW.signing_target IS DISTINCT FROM OLD.signing_target
     OR NEW.order_count IS DISTINCT FROM OLD.order_count
     OR NEW.total_amount IS DISTINCT FROM OLD.total_amount
     OR NEW.currency IS DISTINCT FROM OLD.currency
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'payment_order_batches: identity and totals are immutable'
      USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.provider_batch_id IS NOT NULL AND NEW.provider_batch_id IS DISTINCT FROM OLD.provider_batch_id THEN
    RAISE EXCEPTION 'payment_order_batches: provider_batch_id is written once'
      USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.status IS DISTINCT FROM OLD.status THEN
    v_allowed := CASE OLD.status
      WHEN 'created' THEN ARRAY['awaiting_signature', 'awaiting_second_signer', 'signed',
                                'rejected', 'cancelled', 'failed']
      WHEN 'awaiting_signature' THEN ARRAY['created', 'awaiting_second_signer', 'signed',
                                           'rejected', 'cancelled', 'failed']
      WHEN 'awaiting_second_signer' THEN ARRAY['signed', 'rejected', 'cancelled', 'failed']
      ELSE ARRAY[]::text[]
    END;
    IF NOT (NEW.status = ANY(v_allowed)) THEN
      RAISE EXCEPTION 'payment_order_batches: status % cannot move to %', OLD.status, NEW.status
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  RETURN NEW;
END;
$$;
