CREATE FUNCTION public.enforce_dimension_value_retention() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public'
    AS $$
DECLARE
  v_dim_no int;
  v_budget text;
BEGIN
  SELECT d.sie_dim_no INTO v_dim_no
  FROM public.dimensions d
  WHERE d.id = OLD.dimension_id;

  IF v_dim_no IS NULL THEN
    -- Parent dimension row already gone (same-statement cascade edge): the
    -- registry guard checked the dimension's number before it went. This is
    -- also how the sandbox teardown reaches values (DELETE FROM dimensions),
    -- so its demo budget lines never block it.
    RETURN OLD;
  END IF;

  IF EXISTS (
    SELECT 1
    FROM public.journal_entries je
    JOIN public.journal_entry_lines jel ON jel.journal_entry_id = je.id
    WHERE je.company_id = OLD.company_id
      AND je.status IN ('posted', 'reversed')
      AND jel.dimensions ->> v_dim_no::text = OLD.code
  ) THEN
    RAISE EXCEPTION 'Värdet "%" används på bokförda verifikat och kan inte tas bort: arkivera det istället.',
      OLD.code;
  END IF;

  -- A budget line keeps its tag as text, like a journal line. Inside the
  -- destructive window (gnubok.allow_delete: reset_fiscal_year and
  -- undo_sie_import removing the values an import created) the budget does
  -- not stop the removal: the tag stays on the line, and the re-import that
  -- usually follows creates the same code again.
  IF coalesce(current_setting('gnubok.allow_delete', true), '') <> 'true' THEN
    SELECT b.name INTO v_budget
    FROM public.budget_lines bl
    JOIN public.budgets b ON b.id = bl.budget_id
    WHERE bl.company_id = OLD.company_id
      AND bl.dimensions ->> v_dim_no::text = OLD.code
    ORDER BY b.name
    LIMIT 1;
  END IF;
  IF v_budget IS NOT NULL THEN
    RAISE EXCEPTION 'Värdet "%" används i budgeten "%" och kan inte tas bort: arkivera det istället.',
      OLD.code, v_budget;
  END IF;

  RETURN OLD;
END;
$$;
