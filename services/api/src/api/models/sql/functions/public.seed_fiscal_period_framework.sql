CREATE FUNCTION public.seed_fiscal_period_framework() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
  v_previous text;
  v_previous_source text;
  v_default text;
BEGIN
  SELECT f.framework, f.source
    INTO v_previous, v_previous_source
    FROM public.fiscal_period_frameworks f
    JOIN public.fiscal_periods p ON p.id = f.fiscal_period_id
   WHERE p.company_id = NEW.company_id
     AND p.id <> NEW.id
     AND (p.id = NEW.previous_period_id OR p.period_end = NEW.period_start - 1)
   ORDER BY coalesce(p.id = NEW.previous_period_id, false) DESC, p.period_end DESC
   LIMIT 1;

  IF v_previous IS NULL THEN
    SELECT c.accounting_framework INTO v_default
      FROM public.companies c
     WHERE c.id = NEW.company_id;
  END IF;

  INSERT INTO public.fiscal_period_frameworks (company_id, fiscal_period_id, framework, source)
  VALUES (
    NEW.company_id,
    NEW.id,
    coalesce(v_previous, v_default, 'k2'),
    CASE
      WHEN v_previous IS NOT NULL AND v_previous_source <> 'company_default' THEN 'previous_year'
      ELSE 'company_default'
    END
  )
  ON CONFLICT (fiscal_period_id) DO NOTHING;
  RETURN NEW;
END;
$$;
