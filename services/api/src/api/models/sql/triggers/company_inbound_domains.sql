CREATE TRIGGER audit_company_inbound_domains AFTER INSERT OR DELETE OR UPDATE ON public.company_inbound_domains FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER company_inbound_domains_updated_at BEFORE UPDATE ON public.company_inbound_domains FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
