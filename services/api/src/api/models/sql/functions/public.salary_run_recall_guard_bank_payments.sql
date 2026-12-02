CREATE FUNCTION public.salary_run_recall_guard_bank_payments() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_live  int;
  v_ids   uuid[];
  v_actor uuid := app.current_user_id();
BEGIN
  IF NEW.status NOT IN ('draft', 'review') OR OLD.status IN ('draft', 'review') THEN
    RETURN NEW;
  END IF;

  SELECT count(*) INTO v_live
    FROM public.payment_orders po
   WHERE po.company_id = OLD.company_id
     AND po.salary_run_id = OLD.id
     AND po.purpose = 'salary'
     AND po.status IN ('approved', 'submitted', 'awaiting_signature', 'awaiting_second_signer', 'accepted', 'executed');
  IF v_live > 0 THEN
    RAISE EXCEPTION 'salary run % has % bank payment(s) approved, at the bank or executed', OLD.id, v_live
      USING ERRCODE = 'check_violation',
            HINT = 'salary_run_in_bank_payment';
  END IF;

  WITH cancelled AS (
    UPDATE public.payment_orders po
       SET status = 'cancelled', cancelled_at = now(), cancelled_by = v_actor
     WHERE po.company_id = OLD.company_id
       AND po.salary_run_id = OLD.id
       AND po.purpose = 'salary'
       AND po.status = 'draft'
    RETURNING po.id
  )
  SELECT array_agg(id) INTO v_ids FROM cancelled;
  IF v_ids IS NOT NULL THEN
    INSERT INTO public.payment_order_events
      (company_id, payment_order_id, event_type, from_status, to_status, actor_user_id, detail)
    SELECT OLD.company_id, id, 'cancelled', 'draft', 'cancelled', v_actor,
           jsonb_build_object('reason', 'salary_run_recalled')
      FROM unnest(v_ids) AS id;
  END IF;
  RETURN NEW;
END;
$$;
