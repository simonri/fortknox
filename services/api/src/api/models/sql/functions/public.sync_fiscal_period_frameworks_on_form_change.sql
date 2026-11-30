CREATE FUNCTION public.sync_fiscal_period_frameworks_on_form_change() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
  UPDATE public.fiscal_period_frameworks f
     SET framework = NEW.accounting_framework,
         source = 'company_default',
         previous_framework = f.framework,
         change_reason = NULL,
         previously_applied_k2 = NULL,
         special_reasons_confirmed = NULL,
         stated_previous_year_framework = NULL,
         user_id = app.current_user_id(),
         decided_at = NULL
    FROM public.fiscal_periods p
   WHERE p.id = f.fiscal_period_id
     AND f.company_id = NEW.id
     AND f.framework IS DISTINCT FROM NEW.accounting_framework
     AND NOT coalesce(p.is_closed, false)
     AND p.locked_at IS NULL
     AND NOT EXISTS (
       SELECT 1 FROM public.company_settings cs
        WHERE cs.company_id = NEW.id
          AND cs.bookkeeping_locked_through IS NOT NULL
          AND cs.bookkeeping_locked_through >= p.period_end
     )
     AND NOT EXISTS (
       SELECT 1 FROM public.annual_report_versions v
        WHERE v.fiscal_period_id = p.id
          AND v.status IN ('ready_for_signature', 'signed', 'filed', 'registered')
     );
  RETURN NEW;
END;
$$;
