CREATE FUNCTION public.salary_run_payable_amounts(p_company_id uuid, p_salary_run_id uuid) RETURNS TABLE(employee_id uuid, effective_net numeric, paid_before numeric, payable numeric)
    LANGUAGE sql STABLE
    SET search_path TO 'public'
    AS $$
  WITH RECURSIVE
  run AS (
    SELECT sr.corrects_run_id
      FROM public.salary_runs sr
     WHERE sr.id = p_salary_run_id
       AND sr.company_id = p_company_id
  ),
  -- The runs the correction replaces, the corrected run first. Depth-capped:
  -- a chain is a correction of a correction at most a handful of times.
  chain (run_id, next_id, depth) AS (
    SELECT prev.id, prev.corrects_run_id, 1
      FROM run
      JOIN public.salary_runs prev ON prev.id = run.corrects_run_id AND prev.company_id = p_company_id
    UNION ALL
    SELECT prev.id, prev.corrects_run_id, c.depth + 1
      FROM chain c
      JOIN public.salary_runs prev ON prev.id = c.next_id AND prev.company_id = p_company_id
     WHERE c.depth < 50
  ),
  current_run AS (
    SELECT sre.employee_id,
           round(sre.net_salary + (sre.tax_withheld - coalesce(sre.tax_withheld_override, sre.tax_withheld)), 2) AS effective_net
      FROM public.salary_run_employees sre
     WHERE sre.salary_run_id = p_salary_run_id
       AND sre.company_id = p_company_id
  ),
  paid AS (
    SELECT sre.employee_id,
           max(greatest(round(sre.net_salary + (sre.tax_withheld - coalesce(sre.tax_withheld_override, sre.tax_withheld)), 2), 0)) AS paid_before
      FROM public.salary_run_employees sre
     WHERE sre.salary_run_id IN (SELECT c.run_id FROM chain c)
       AND sre.company_id = p_company_id
     GROUP BY sre.employee_id
  )
  SELECT coalesce(cr.employee_id, p.employee_id),
         coalesce(cr.effective_net, 0),
         coalesce(p.paid_before, 0),
         CASE
           WHEN (SELECT run.corrects_run_id FROM run) IS NOT NULL AND NOT EXISTS (SELECT 1 FROM chain) THEN NULL
           ELSE coalesce(cr.effective_net, 0) - coalesce(p.paid_before, 0)
         END
    FROM current_run cr
    FULL JOIN paid p ON p.employee_id = cr.employee_id
$$;
