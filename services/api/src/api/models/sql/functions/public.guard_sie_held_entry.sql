CREATE FUNCTION public.guard_sie_held_entry() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE v_hold uuid; v_phase text; v_original_batch uuid; v_repair uuid;
BEGIN
  IF NEW.import_batch_id IS NULL AND (TG_OP='UPDATE' OR NEW.correction_of_id IS NOT NULL OR NEW.reverses_id IS NOT NULL) THEN
    v_repair:=coalesce(public.sie_active_repair_for_entry(NEW.id),
      public.sie_active_repair_for_entry(NEW.correction_of_id),public.sie_active_repair_for_entry(NEW.reverses_id));
  END IF;
  IF v_repair IS NOT NULL THEN
    IF current_user NOT IN ('anon','authenticated','service_role') AND
      current_setting('app.sie_repair_job',true)=v_repair::text AND
      (NEW.source_type='storno' OR (TG_OP='UPDATE' AND NEW.status='reversed')) THEN RETURN NEW; END IF;
    RAISE EXCEPTION 'SIE_IMPORT_HOLD: granskad dubbletträttelse pågår' USING ERRCODE='55000';
  END IF;
  -- Native unrelated bookkeeping does not depend on the import. In particular
  -- commit_journal_entry already owns its sequence lock when this trigger runs.
  IF NEW.import_batch_id IS NULL AND NEW.correction_of_id IS NULL AND
    NEW.source_type NOT IN ('import','opening_balance','year_end','storno') THEN RETURN NEW; END IF;
  SELECT import_hold INTO v_hold FROM public.fiscal_periods
    WHERE id = NEW.fiscal_period_id AND company_id = NEW.company_id FOR SHARE NOWAIT;
  IF v_hold IS NULL THEN RETURN NEW; END IF;
  SELECT job_phase INTO v_phase FROM public.sie_imports WHERE id = v_hold;
  IF current_user NOT IN ('anon','authenticated','service_role') THEN
    IF NEW.import_batch_id = v_hold AND v_phase IN ('vouchers','finalize') AND
      ((TG_OP = 'INSERT' AND NEW.status = 'draft') OR
       (TG_OP = 'UPDATE' AND OLD.status = 'draft' AND NEW.status = 'posted')) THEN RETURN NEW; END IF;
    IF v_phase = 'undo' THEN
      IF TG_OP = 'UPDATE' AND NEW.import_batch_id = v_hold AND NEW.status = 'reversed' THEN RETURN NEW; END IF;
      IF NEW.source_type = 'storno' THEN
        SELECT import_batch_id INTO v_original_batch FROM public.journal_entries WHERE id = NEW.reverses_id AND company_id = NEW.company_id;
        IF v_original_batch = v_hold THEN RETURN NEW; END IF;
      END IF;
    END IF;
  END IF;
  IF NEW.correction_of_id IS NOT NULL AND EXISTS (SELECT 1 FROM public.journal_entries
    WHERE id = NEW.correction_of_id AND company_id = NEW.company_id AND import_batch_id = v_hold) THEN
    RAISE EXCEPTION 'SIE_IMPORT_HOLD: vänta med rättelser tills importen är slutförd' USING ERRCODE = '55000';
  END IF;
  -- Ordinary unrelated bookkeeping remains usable; work that changes the
  -- import or period balances' initialization must wait for finalization.
  IF NEW.import_batch_id IS NOT NULL OR NEW.source_type IN ('import','opening_balance','year_end','storno') THEN
    RAISE EXCEPTION 'SIE_IMPORT_HOLD: importen pågår eller är oavslutad' USING ERRCODE = '55000';
  END IF;
  RETURN NEW;
END;
$$;
