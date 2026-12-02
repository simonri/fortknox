CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.finance_leases FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_finance_leases AFTER INSERT OR DELETE OR UPDATE ON public.finance_leases FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_finance_leases BEFORE UPDATE ON public.finance_leases FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
