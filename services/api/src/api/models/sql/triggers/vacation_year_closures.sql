CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.vacation_year_closures FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();
