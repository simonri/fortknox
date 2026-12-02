CREATE FUNCTION public.guard_kontantmetod_cutoff_entry() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
DECLARE
  v_entry_status text;
  v_entry_date date;
  v_period_end date;
  v_invoice_date date;
  v_credit_note boolean;
  v_link uuid;
BEGIN
  IF NEW.kind IN ('receivable_invoice', 'payable_invoice') THEN
    SELECT e.status, e.entry_date
      INTO v_entry_status, v_entry_date
    FROM public.journal_entries e
    WHERE e.id = NEW.journal_entry_id
      AND e.company_id = NEW.company_id
      AND e.source_type = 'year_end'
      AND e.source_id = NEW.fiscal_period_id;

    IF NOT FOUND THEN
      RAISE EXCEPTION 'kontantmetod cut-off marker must reference a year_end journal entry in the same company, anchored to the closed period'
        USING ERRCODE = '23514';
    END IF;

    IF v_entry_status IS DISTINCT FROM 'posted' THEN
      RAISE EXCEPTION 'kontantmetod per-invoice carry marker requires a posted verifikat (status %)', v_entry_status
        USING ERRCODE = '23514';
    END IF;

    SELECT fp.period_end INTO v_period_end
    FROM public.fiscal_periods fp
    WHERE fp.id = NEW.fiscal_period_id
      AND fp.company_id = NEW.company_id;

    IF v_period_end IS NULL OR v_entry_date IS DISTINCT FROM v_period_end THEN
      RAISE EXCEPTION 'kontantmetod per-invoice carry must be dated on the closed period''s last day (entry %, period end %)', v_entry_date, v_period_end
        USING ERRCODE = '23514';
    END IF;

    IF NEW.kind = 'receivable_invoice' THEN
      SELECT i.invoice_date,
             (i.credited_invoice_id IS NOT NULL OR COALESCE(i.total, 0) < 0),
             i.journal_entry_id
        INTO v_invoice_date, v_credit_note, v_link
      FROM public.invoices i
      WHERE i.id = NEW.invoice_id
        AND i.company_id = NEW.company_id;
    ELSE
      SELECT si.invoice_date,
             COALESCE(si.is_credit_note, false),
             si.registration_journal_entry_id
        INTO v_invoice_date, v_credit_note, v_link
      FROM public.supplier_invoices si
      WHERE si.id = NEW.supplier_invoice_id
        AND si.company_id = NEW.company_id;
    END IF;

    IF NOT FOUND THEN
      RAISE EXCEPTION 'kontantmetod per-invoice carry must reference an invoice in the same company'
        USING ERRCODE = '23514';
    END IF;

    IF v_invoice_date IS NULL OR v_invoice_date > v_period_end THEN
      RAISE EXCEPTION 'kontantmetod per-invoice carry: the invoice is dated %, after the closed period ending %', v_invoice_date, v_period_end
        USING ERRCODE = '23514';
    END IF;

    IF v_link IS NOT NULL AND v_link <> NEW.journal_entry_id THEN
      RAISE EXCEPTION 'kontantmetod per-invoice carry: the invoice is already linked to verifikat %', v_link
        USING ERRCODE = '23514';
    END IF;

    -- At most one posted carry per invoice. The link check above cannot see
    -- a second carry once the link was released or lost (a stornoed carry
    -- restored by delete_last_voucher, a link moved by hand before
    -- 20261018131120), and two posted carries declare the year-1 moms twice.
    IF EXISTS (
      SELECT 1
      FROM public.kontantmetod_cutoff_entries k
      JOIN public.journal_entries e ON e.id = k.journal_entry_id
      WHERE k.kind = NEW.kind
        AND k.journal_entry_id <> NEW.journal_entry_id
        AND e.status = 'posted'
        AND (
          (NEW.kind = 'receivable_invoice' AND k.invoice_id = NEW.invoice_id)
          OR (NEW.kind = 'payable_invoice' AND k.supplier_invoice_id = NEW.supplier_invoice_id)
        )
    ) THEN
      RAISE EXCEPTION 'KONTANTMETOD_CARRY_ALREADY_LIVE'
        USING ERRCODE = '23514',
              DETAIL = format('invoice %s already has a posted kontantmetod year-end carry',
                              COALESCE(NEW.invoice_id, NEW.supplier_invoice_id)),
              HINT = 'An invoice is carried once. Storno the existing carry on its own date before carrying it again.';
    END IF;

    IF NEW.kind = 'receivable_invoice' AND NOT EXISTS (
      SELECT 1 FROM public.journal_entry_lines l
      WHERE l.journal_entry_id = NEW.journal_entry_id
        AND l.account_number LIKE '151%'
        AND (CASE WHEN v_credit_note THEN l.credit_amount ELSE l.debit_amount END) > 0
    ) THEN
      RAISE EXCEPTION 'kontantmetod per-invoice carry of a customer invoice must hold its 151x % leg', CASE WHEN v_credit_note THEN 'credit' ELSE 'debit' END
        USING ERRCODE = '23514';
    END IF;

    IF NEW.kind = 'payable_invoice' AND NOT EXISTS (
      SELECT 1 FROM public.journal_entry_lines l
      WHERE l.journal_entry_id = NEW.journal_entry_id
        AND l.account_number LIKE '244%'
        AND (CASE WHEN v_credit_note THEN l.debit_amount ELSE l.credit_amount END) > 0
    ) THEN
      RAISE EXCEPTION 'kontantmetod per-invoice carry of a supplier invoice must hold its 244x % leg', CASE WHEN v_credit_note THEN 'debit' ELSE 'credit' END
        USING ERRCODE = '23514';
    END IF;

    RETURN NEW;
  END IF;

  IF current_user NOT IN ('anon', 'authenticated', 'service_role') THEN
    RETURN NEW;
  END IF;

  IF NEW.kind IN ('receivable_reversal', 'payable_reversal') THEN
    RAISE EXCEPTION 'kontantmetod vändning markers are retired: the year-end cut-off is carried per invoice (årsomföring) and nothing new is excluded from the momsdeklaration'
      USING ERRCODE = '23514';
  END IF;

  IF NOT EXISTS (
    SELECT 1 FROM public.journal_entries e
    WHERE e.id = NEW.journal_entry_id
      AND e.company_id = NEW.company_id
      AND e.source_type = 'year_end'
      AND e.source_id = NEW.fiscal_period_id
  ) THEN
    RAISE EXCEPTION 'kontantmetod cut-off marker must reference a year_end journal entry in the same company, anchored to the closed period'
      USING ERRCODE = '23514';
  END IF;

  RETURN NEW;
END;
$$;
