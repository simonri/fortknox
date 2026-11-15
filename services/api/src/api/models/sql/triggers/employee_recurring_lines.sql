CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.employee_recurring_lines FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_employee_recurring_lines AFTER INSERT OR DELETE OR UPDATE ON public.employee_recurring_lines FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_employee_recurring_lines BEFORE UPDATE ON public.employee_recurring_lines FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
