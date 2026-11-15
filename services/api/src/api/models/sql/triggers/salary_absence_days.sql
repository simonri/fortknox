CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.salary_absence_days FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER salary_absence_days_24h_cap BEFORE INSERT OR UPDATE ON public.salary_absence_days FOR EACH ROW EXECUTE FUNCTION public.check_salary_day_hours_cap();

CREATE TRIGGER salary_absence_days_assign_franvaro_specnum BEFORE INSERT ON public.salary_absence_days FOR EACH ROW EXECUTE FUNCTION public.assign_franvaro_specifikationsnummer();

CREATE TRIGGER salary_absence_days_assign_franvaro_specnum_update BEFORE UPDATE OF absence_type ON public.salary_absence_days FOR EACH ROW WHEN (((new.absence_type = ANY (ARRAY['vab'::text, 'parental'::text])) AND (old.franvaro_specifikationsnummer IS NULL))) EXECUTE FUNCTION public.assign_franvaro_specifikationsnummer_on_update();

CREATE TRIGGER salary_absence_days_updated_at BEFORE UPDATE ON public.salary_absence_days FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
