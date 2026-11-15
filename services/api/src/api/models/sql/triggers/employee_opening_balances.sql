CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.employee_opening_balances FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER employee_opening_balances_updated_at BEFORE UPDATE ON public.employee_opening_balances FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER enforce_opening_balances_lock BEFORE INSERT OR UPDATE ON public.employee_opening_balances FOR EACH ROW EXECUTE FUNCTION public.enforce_opening_balances_lock();
