CREATE TRIGGER audit_service_accounts AFTER INSERT OR UPDATE ON public.service_accounts FOR EACH ROW EXECUTE FUNCTION public.audit_service_accounts();

CREATE TRIGGER service_accounts_agent_identity AFTER INSERT OR UPDATE OF revoked_at ON public.service_accounts FOR EACH ROW EXECUTE FUNCTION public.service_accounts_agent_identity();

CREATE TRIGGER service_accounts_guard BEFORE INSERT OR UPDATE ON public.service_accounts FOR EACH ROW EXECUTE FUNCTION public.service_accounts_guard();

CREATE TRIGGER service_accounts_revoke_keys AFTER UPDATE ON public.service_accounts FOR EACH ROW EXECUTE FUNCTION public.service_accounts_revoke_keys();
