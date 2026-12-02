CREATE TRIGGER audit_company_attest_limits_delete AFTER DELETE ON public.company_attest_limits FOR EACH ROW EXECUTE FUNCTION public.audit_company_attest_limits();

CREATE TRIGGER audit_company_attest_limits_insert AFTER INSERT ON public.company_attest_limits FOR EACH ROW EXECUTE FUNCTION public.audit_company_attest_limits();

CREATE TRIGGER audit_company_attest_limits_update AFTER UPDATE ON public.company_attest_limits FOR EACH ROW WHEN (((old.max_amount_sek IS DISTINCT FROM new.max_amount_sek) OR (old.scope IS DISTINCT FROM new.scope) OR (old.user_id IS DISTINCT FROM new.user_id))) EXECUTE FUNCTION public.audit_company_attest_limits();

CREATE TRIGGER company_attest_limits_updated_at BEFORE UPDATE ON public.company_attest_limits FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
