CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.contract_revenue_contracts FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_contract_revenue_contracts AFTER INSERT OR DELETE OR UPDATE ON public.contract_revenue_contracts FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_contract_revenue_contracts BEFORE UPDATE ON public.contract_revenue_contracts FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
