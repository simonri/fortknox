CREATE TRIGGER app_releases_immutable BEFORE DELETE OR UPDATE ON public.app_releases FOR EACH ROW EXECUTE FUNCTION public.audit_log_immutable();
