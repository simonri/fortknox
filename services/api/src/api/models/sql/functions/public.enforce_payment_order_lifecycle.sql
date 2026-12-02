CREATE FUNCTION public.enforce_payment_order_lifecycle() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_allowed text[];
BEGIN
  -- Identity never changes.
  IF NEW.id IS DISTINCT FROM OLD.id
     OR NEW.company_id IS DISTINCT FROM OLD.company_id
     OR NEW.user_id IS DISTINCT FROM OLD.user_id
     OR NEW.purpose IS DISTINCT FROM OLD.purpose
     OR NEW.supplier_invoice_id IS DISTINCT FROM OLD.supplier_invoice_id
     OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
     OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'payment_orders: identity columns are immutable'
      USING ERRCODE = 'check_violation';
  END IF;
  -- Except the end-to-end id of an order claimed again: a new payment gets a
  -- new id, once a 'submitted' event keeps the old one for settlement.
  IF NEW.end_to_end_id IS DISTINCT FROM OLD.end_to_end_id
     AND NOT (OLD.status = 'approved' AND NEW.status = 'submitted' AND OLD.submitted_at IS NOT NULL
              AND EXISTS (SELECT 1 FROM public.payment_order_events e
                           WHERE e.payment_order_id = OLD.id
                             AND e.company_id = OLD.company_id
                             AND e.event_type = 'submitted'
                             AND e.detail ->> 'previous_end_to_end_id' = OLD.end_to_end_id)) THEN
    RAISE EXCEPTION 'payment_orders: identity columns are immutable (the end-to-end id is renewed only by a new claim that keeps the old one)'
      USING ERRCODE = 'check_violation';
  END IF;

  -- Rule 1, write-ahead: create_started_at is written right before the bank
  -- is asked to create the payment. While it is set the order stays where it
  -- is, and it is cleared only together with what the bank answered: the
  -- payment id, an unknown outcome, or a refusal or failure before sending,
  -- recorded as provider_error_code on the failed or released order.
  IF OLD.create_started_at IS NULL AND NEW.create_started_at IS NOT NULL THEN
    IF NOT (OLD.status = 'submitted' AND NEW.status = 'submitted'
            AND OLD.provider_payment_id IS NULL AND OLD.outcome_unknown_at IS NULL
            AND NEW.provider_error_code IS NULL
            AND NEW.batch_id IS NOT DISTINCT FROM OLD.batch_id) THEN
      RAISE EXCEPTION 'payment_orders: a create starts only on a claimed order the bank holds nothing for'
        USING ERRCODE = 'check_violation';
    END IF;
  ELSIF OLD.create_started_at IS NOT NULL AND NEW.create_started_at IS NULL THEN
    IF NOT (NEW.provider_payment_id IS NOT NULL
            OR NEW.outcome_unknown_at IS NOT NULL
            OR (NEW.status IN ('approved', 'failed') AND NEW.provider_error_code IS NOT NULL)) THEN
      RAISE EXCEPTION 'payment_orders: a create in flight ends only with what the bank answered'
        USING ERRCODE = 'check_violation';
    END IF;
  ELSIF OLD.create_started_at IS NOT NULL THEN
    IF NEW.create_started_at IS DISTINCT FROM OLD.create_started_at
       OR NEW.status IS DISTINCT FROM OLD.status
       OR NEW.batch_id IS DISTINCT FROM OLD.batch_id THEN
      RAISE EXCEPTION 'payment_orders: nothing moves an order while its create is in flight'
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;

  -- The instruction is what a person attested and the bank received. It can
  -- only be edited while the order is a draft (un-approving an order moves it
  -- back to draft first, so the edit is attested again).
  IF OLD.status <> 'draft' AND (
       NEW.amount IS DISTINCT FROM OLD.amount
       OR NEW.currency IS DISTINCT FROM OLD.currency
       OR NEW.requested_execution_date IS DISTINCT FROM OLD.requested_execution_date
       OR NEW.cash_account_id IS DISTINCT FROM OLD.cash_account_id
       OR NEW.debtor_snapshot IS DISTINCT FROM OLD.debtor_snapshot
       OR NEW.payee_type IS DISTINCT FROM OLD.payee_type
       OR NEW.payee_bankgiro IS DISTINCT FROM OLD.payee_bankgiro
       OR NEW.payee_plusgiro IS DISTINCT FROM OLD.payee_plusgiro
       OR NEW.payee_clearing IS DISTINCT FROM OLD.payee_clearing
       OR NEW.payee_account IS DISTINCT FROM OLD.payee_account
       OR NEW.payee_iban IS DISTINCT FROM OLD.payee_iban
       OR NEW.payee_bic IS DISTINCT FROM OLD.payee_bic
       OR NEW.payee_name IS DISTINCT FROM OLD.payee_name
       OR NEW.payee_source IS DISTINCT FROM OLD.payee_source
       OR NEW.payee_check IS DISTINCT FROM OLD.payee_check
       OR NEW.reference_type IS DISTINCT FROM OLD.reference_type
       OR NEW.reference IS DISTINCT FROM OLD.reference) THEN
    RAISE EXCEPTION 'payment_orders: the instruction can only change while the order is a draft (status %)', OLD.status
      USING ERRCODE = 'check_violation';
  END IF;

  -- A signing: an order joins one before the bank has it; a payment the bank
  -- already holds may move to a new signing (a basket signed again without an
  -- order that dropped out); going back to approved leaves the signing.
  IF NEW.batch_id IS DISTINCT FROM OLD.batch_id THEN
    IF OLD.status IN ('draft', 'approved') THEN
      NULL;
    ELSIF OLD.status = 'submitted' AND NEW.status = 'submitted'
          AND NEW.batch_id IS NOT NULL
          AND OLD.provider_payment_id IS NOT NULL
          AND NEW.provider_payment_id IS NOT DISTINCT FROM OLD.provider_payment_id THEN
      NULL;
    ELSIF OLD.status = 'submitted' AND NEW.status = 'approved' AND NEW.batch_id IS NULL THEN
      NULL;
    ELSE
      RAISE EXCEPTION 'payment_orders: batch_id can only change before signing (status %)', OLD.status
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;

  -- Provider identity is written once. The payment id may be cleared only on
  -- the way back to approved, after the bank confirmed the cancel of exactly
  -- that payment (rule 2).
  IF OLD.provider IS NOT NULL AND NEW.provider IS DISTINCT FROM OLD.provider THEN
    RAISE EXCEPTION 'payment_orders: provider is written once'
      USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.provider_payment_id IS NOT NULL AND NEW.provider_payment_id IS DISTINCT FROM OLD.provider_payment_id THEN
    IF NOT (NEW.provider_payment_id IS NULL
            AND OLD.status = 'submitted' AND NEW.status = 'approved'
            AND EXISTS (SELECT 1 FROM public.payment_order_events e
                         WHERE e.payment_order_id = OLD.id
                           AND e.company_id = OLD.company_id
                           AND e.event_type = 'provider_cancelled'
                           AND e.detail ->> 'provider_payment_id' = OLD.provider_payment_id)) THEN
      RAISE EXCEPTION 'payment_orders: provider_payment_id is written once and cleared only after the bank confirmed its cancel'
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;

  -- Rule 1: an outcome nobody knows is resolved by the debit, the bank's own
  -- id, or a person's cancel, never by an automatic failure or re-approval.
  IF OLD.outcome_unknown_at IS NOT NULL THEN
    IF NEW.status IS DISTINCT FROM OLD.status
       AND NOT (NEW.status = 'executed' OR (NEW.status = 'cancelled' AND NEW.cancelled_by IS NOT NULL)) THEN
      RAISE EXCEPTION 'payment_orders: an order whose bank outcome is unknown is settled by its debit or cancelled by a person, not moved to %', NEW.status
        USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.status = 'submitted' AND NEW.outcome_unknown_at IS NULL AND NEW.provider_payment_id IS NULL THEN
      RAISE EXCEPTION 'payment_orders: an unknown bank outcome is cleared only together with the bank''s payment id'
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;

  IF NEW.status IS DISTINCT FROM OLD.status THEN
    v_allowed := CASE OLD.status
      WHEN 'draft' THEN ARRAY['approved', 'cancelled']
      WHEN 'approved' THEN ARRAY['draft', 'submitted', 'cancelled', 'failed']
      -- Back to 'approved' only when the bank holds nothing (checked below).
      WHEN 'submitted' THEN ARRAY['approved', 'awaiting_signature', 'awaiting_second_signer', 'accepted',
                                  'executed', 'rejected', 'cancelled', 'failed']
      -- Back to 'submitted' when a BankID signing was abandoned or timed out:
      -- the payment still exists at the bank and can be signed again.
      WHEN 'awaiting_signature' THEN ARRAY['submitted', 'awaiting_second_signer', 'accepted',
                                           'executed', 'rejected', 'cancelled', 'failed']
      WHEN 'awaiting_second_signer' THEN ARRAY['accepted', 'executed', 'rejected', 'cancelled', 'failed']
      WHEN 'accepted' THEN ARRAY['executed', 'rejected', 'cancelled', 'failed']
      ELSE ARRAY[]::text[]  -- executed, rejected, cancelled, failed are final
    END;
    IF NOT (NEW.status = ANY(v_allowed)) THEN
      RAISE EXCEPTION 'payment_orders: status % cannot move to %', OLD.status, NEW.status
        USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.status = 'submitted' AND NEW.status = 'approved' AND NEW.provider_payment_id IS NOT NULL THEN
      RAISE EXCEPTION 'payment_orders: an order goes back to approved only when the bank holds no payment for it'
        USING ERRCODE = 'check_violation';
    END IF;
    -- A claimed order without a payment id is cancelled only by a person,
    -- once its outcome is known to be unknown: a create in flight, or one
    -- that never started, ends on its own (rule 1).
    IF OLD.status = 'submitted' AND NEW.status = 'cancelled' AND NEW.provider_payment_id IS NULL
       AND NOT (OLD.outcome_unknown_at IS NOT NULL AND NEW.cancelled_by IS NOT NULL) THEN
      RAISE EXCEPTION 'payment_orders: a claimed order without a payment id is cancelled only by a person, once its bank outcome is unknown'
        USING ERRCODE = 'check_violation';
    END IF;
  END IF;

  RETURN NEW;
END;
$$;
