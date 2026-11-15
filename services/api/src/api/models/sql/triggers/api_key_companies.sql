CREATE TRIGGER trg_api_key_companies_revoke_on_empty AFTER DELETE ON public.api_key_companies FOR EACH ROW EXECUTE FUNCTION public.revoke_api_key_on_emptied_allowlist();
