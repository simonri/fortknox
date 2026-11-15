CREATE FUNCTION public.guard_sie_held_lines() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE v_entry public.journal_entries; v_hold uuid;
BEGIN
  FOR v_entry IN SELECT * FROM public.journal_entries WHERE id IN (
    CASE WHEN TG_OP<>'INSERT' THEN OLD.journal_entry_id END,
    CASE WHEN TG_OP<>'DELETE' THEN NEW.journal_entry_id END) ORDER BY fiscal_period_id,id
  LOOP
    IF v_entry.import_batch_id IS NOT NULL OR v_entry.source_type='import' THEN
      SELECT import_hold INTO v_hold FROM public.fiscal_periods
        WHERE id=v_entry.fiscal_period_id FOR SHARE NOWAIT;
      IF public.sie_active_repair_for_entry(v_entry.id) IS NOT NULL OR
        (v_hold=v_entry.import_batch_id AND v_entry.status<>'draft') THEN
        RAISE EXCEPTION 'SIE_IMPORT_HOLD: vänta med rättelser tills importen är slutförd' USING ERRCODE='55000';
      END IF;
    END IF;
  END LOOP;
  IF TG_OP='DELETE' THEN RETURN OLD; END IF;
  RETURN NEW;
END;
$$;
