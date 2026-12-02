CREATE TRIGGER audit_signing_requests AFTER INSERT OR DELETE OR UPDATE ON public.signing_requests FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER signing_requests_guard BEFORE DELETE OR UPDATE ON public.signing_requests FOR EACH ROW EXECUTE FUNCTION public.signing_requests_guard();

CREATE TRIGGER zz_set_updated_at_signing_requests BEFORE UPDATE ON public.signing_requests FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
