CREATE FUNCTION public.guard_bank_row_single_booking() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_row uuid;
  v_other uuid;
BEGIN
  IF NEW.status IS DISTINCT FROM 'posted' OR (TG_OP = 'UPDATE' AND OLD.status = 'posted') THEN
    RETURN NEW;
  END IF;

  FOR v_row IN
    SELECT (c->>'transaction_id')::uuid FROM jsonb_array_elements(NEW.bank_booking_context) c
    UNION
    SELECT NEW.source_id WHERE NEW.source_type = 'bank_transaction' AND NEW.source_id IS NOT NULL
  LOOP
    -- The row's pointer or bank_line link at a live verifikat. This one is
    -- not posted in the table yet, so it is never its own anchor.
    SELECT public.bank_row_posted_anchor(t.company_id, t.id, t.journal_entry_id)
      INTO v_other
      FROM public.transactions t
     WHERE t.company_id = NEW.company_id AND t.id = v_row;

    -- Another posted verifikat booked from the row or naming it in its bank
    -- booking context: a booking whose claim never landed. The first by
    -- voucher number, as the gate names it.
    IF v_other IS NULL THEN
      SELECT j.id INTO v_other
        FROM public.posted_entries_naming_bank_row(NEW.company_id, v_row) n(e)
        JOIN public.journal_entries j ON j.id = n.e AND j.company_id = NEW.company_id
       WHERE n.e <> NEW.id
       ORDER BY j.voucher_number, j.id
       LIMIT 1;
    END IF;

    -- One booked from the row and reversed, whose correction books its money
    -- on: the row stays booked through the correction.
    IF v_other IS NULL THEN
      SELECT c.id INTO v_other
        FROM public.journal_entries j
       CROSS JOIN LATERAL (SELECT public.standing_correction(j.id) AS id) c
       WHERE j.company_id = NEW.company_id
         AND j.source_type = 'bank_transaction'
         AND j.source_id = v_row
         AND j.status = 'reversed'
         AND j.id <> NEW.id
         AND c.id IS NOT NULL
       ORDER BY j.voucher_number, j.id
       LIMIT 1;
    END IF;

    IF v_other IS NOT NULL AND v_other <> NEW.id THEN
      RAISE EXCEPTION 'BANK_ROW_ALREADY_BOOKED'
        USING ERRCODE = 'PT409',
              DETAIL = jsonb_build_object('transaction_id', v_row, 'journal_entry_id', v_other)::text;
    END IF;
  END LOOP;

  RETURN NEW;
END;
$$;
