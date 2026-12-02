CREATE TRIGGER api_keys_guard_jwt_writes BEFORE INSERT OR UPDATE ON public.api_keys FOR EACH ROW EXECUTE FUNCTION public.api_keys_guard_jwt_writes();

CREATE TRIGGER api_keys_guard_service_account BEFORE INSERT OR UPDATE ON public.api_keys FOR EACH ROW EXECUTE FUNCTION public.api_keys_guard_service_account();

CREATE TRIGGER api_keys_revoke_agent_identity AFTER UPDATE OF revoked_at ON public.api_keys FOR EACH ROW EXECUTE FUNCTION public.api_keys_revoke_agent_identity();

CREATE TRIGGER api_keys_set_agent_identity BEFORE INSERT OR UPDATE OF agent_identity_id ON public.api_keys FOR EACH ROW EXECUTE FUNCTION public.api_keys_set_agent_identity();

CREATE TRIGGER audit_api_keys AFTER INSERT OR DELETE ON public.api_keys FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER audit_api_keys_update AFTER UPDATE ON public.api_keys FOR EACH ROW WHEN (((to_jsonb(old.*) - ARRAY['request_count'::text, 'rate_limit_window_start'::text, 'last_used_at'::text, 'updated_at'::text]) IS DISTINCT FROM (to_jsonb(new.*) - ARRAY['request_count'::text, 'rate_limit_window_start'::text, 'last_used_at'::text, 'updated_at'::text]))) EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_api_keys BEFORE UPDATE ON public.api_keys FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
