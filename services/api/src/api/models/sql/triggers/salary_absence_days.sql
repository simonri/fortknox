CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.salary_absence_days FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER salary_absence_days_24h_cap BEFORE INSERT OR UPDATE ON public.salary_absence_days FOR EACH ROW EXECUTE FUNCTION public.check_salary_day_hours_cap();

CREATE TRIGGER salary_absence_days_updated_at BEFORE UPDATE ON public.salary_absence_days FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
