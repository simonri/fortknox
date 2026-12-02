CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.contract_revenue_settings FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_contract_revenue_settings AFTER INSERT OR DELETE OR UPDATE ON public.contract_revenue_settings FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER enforce_contract_revenue_account BEFORE INSERT OR UPDATE OF revenue_account ON public.contract_revenue_settings FOR EACH ROW EXECUTE FUNCTION public.enforce_contract_revenue_account();

CREATE TRIGGER set_updated_at_contract_revenue_settings BEFORE UPDATE ON public.contract_revenue_settings FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
