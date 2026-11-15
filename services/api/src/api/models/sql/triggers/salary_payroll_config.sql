CREATE TRIGGER audit_salary_payroll_config AFTER INSERT OR DELETE OR UPDATE ON public.salary_payroll_config FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();
