CREATE FUNCTION public.inventory_counts_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
BEGIN
  IF pg_trigger_depth() > 1 OR current_setting('gnubok.allow_delete', true) = 'true' THEN
    IF TG_OP = 'DELETE' THEN
      RETURN OLD;
    END IF;
    RETURN NEW;
  END IF;

  IF TG_OP = 'DELETE' THEN
    IF OLD.status <> 'draft' THEN
      RAISE EXCEPTION 'INVENTORY_COUNT_LOCKED: a signed inventory count is kept' USING ERRCODE = '55000';
    END IF;
    RETURN OLD;
  END IF;

  IF NEW.company_id <> OLD.company_id OR NEW.fiscal_period_id <> OLD.fiscal_period_id OR NEW.user_id <> OLD.user_id THEN
    RAISE EXCEPTION 'INVENTORY_COUNT_LOCKED: the company and fiscal year of a count never change' USING ERRCODE = '55000';
  END IF;

  IF OLD.status = 'draft' THEN
    IF NEW.status = 'booked' THEN
      RAISE EXCEPTION 'INVENTORY_COUNT_NOT_SIGNED: a count is signed before it is booked' USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
  END IF;

  IF OLD.status = 'signed' THEN
    IF NEW.balance_date IS DISTINCT FROM OLD.balance_date
       OR NEW.count_date IS DISTINCT FROM OLD.count_date
       OR NEW.roll_forward_note IS DISTINCT FROM OLD.roll_forward_note
       OR NEW.note IS DISTINCT FROM OLD.note
       OR NEW.signer_name IS DISTINCT FROM OLD.signer_name
       OR NEW.signed_at IS DISTINCT FROM OLD.signed_at
       OR NEW.signing_request_id IS DISTINCT FROM OLD.signing_request_id
       OR (OLD.signed_document_id IS NOT NULL AND NEW.signed_document_id IS DISTINCT FROM OLD.signed_document_id)
       OR NEW.status NOT IN ('signed', 'booked')
       OR (NEW.status = 'signed' AND (NEW.journal_entry_id IS NOT NULL OR NEW.booked_at IS NOT NULL)) THEN
      RAISE EXCEPTION 'INVENTORY_COUNT_LOCKED: a signed inventory count only gets booked' USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
  END IF;

  -- booked: the record of what was booked.
  IF ROW(NEW.status, NEW.balance_date, NEW.count_date, NEW.roll_forward_note, NEW.note, NEW.signer_name,
         NEW.signed_at, NEW.signing_request_id, NEW.journal_entry_id, NEW.booked_at)
     IS DISTINCT FROM
     ROW(OLD.status, OLD.balance_date, OLD.count_date, OLD.roll_forward_note, OLD.note, OLD.signer_name,
         OLD.signed_at, OLD.signing_request_id, OLD.journal_entry_id, OLD.booked_at)
     OR (OLD.signed_document_id IS NOT NULL AND NEW.signed_document_id IS DISTINCT FROM OLD.signed_document_id) THEN
    RAISE EXCEPTION 'INVENTORY_COUNT_LOCKED: a booked inventory count never changes' USING ERRCODE = '55000';
  END IF;
  RETURN NEW;
END;
$$;
