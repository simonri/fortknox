CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.salary_payslip_deliveries FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER salary_payslip_deliveries_updated_at BEFORE UPDATE ON public.salary_payslip_deliveries FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
