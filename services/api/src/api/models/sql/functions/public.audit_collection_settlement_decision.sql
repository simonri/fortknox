CREATE FUNCTION public.audit_collection_settlement_decision() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_actor uuid;
  v_desc text;
BEGIN
  IF current_setting('gnubok.sandbox_cleanup', true) = 'true' THEN
    RETURN NEW;
  END IF;
  IF NEW.status = 'ignored' AND OLD.status IS DISTINCT FROM 'ignored' THEN
    v_actor := NEW.ignored_by;
    v_desc := 'Collections payout marked as handled elsewhere: ' || NEW.ignored_reason;
  ELSIF NEW.duplicate_cleared_at IS NOT NULL AND OLD.duplicate_cleared_at IS NULL THEN
    v_actor := NEW.duplicate_cleared_by;
    v_desc := 'Collections payout confirmed as not a duplicate of a voucher booked by hand';
  ELSE
    RETURN NEW;
  END IF;

  INSERT INTO public.audit_log (user_id, company_id, action, table_name, record_id, actor_id, old_state, new_state, description, actor_type, actor_label)
  VALUES (
    v_actor, NEW.company_id, 'UPDATE', TG_TABLE_NAME, NEW.id, v_actor,
    jsonb_build_object('status', OLD.status, 'needs_mapping_reason', OLD.needs_mapping_reason),
    jsonb_build_object(
      'status', NEW.status,
      'needs_mapping_reason', NEW.needs_mapping_reason,
      'duplicate_cleared_at', NEW.duplicate_cleared_at,
      'ignored_reason', NEW.ignored_reason,
      'provider_settlement_ref', NEW.provider_settlement_ref,
      'amount', NEW.amount,
      'payment_date', NEW.payment_date
    ),
    left(v_desc, 1000),
    'user',
    NULL
  );
  RETURN NEW;
END;
$$;
