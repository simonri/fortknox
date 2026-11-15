CREATE TRIGGER audit_company_sending_domains AFTER INSERT OR DELETE OR UPDATE ON public.company_sending_domains FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER company_sending_domains_updated_at BEFORE UPDATE ON public.company_sending_domains FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER guard_company_sending_domain_tenant_write BEFORE INSERT OR UPDATE ON public.company_sending_domains FOR EACH ROW EXECUTE FUNCTION public.guard_company_sending_domain_tenant_write();
