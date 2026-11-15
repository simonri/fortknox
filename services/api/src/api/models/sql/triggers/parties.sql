CREATE TRIGGER audit_parties AFTER INSERT OR DELETE OR UPDATE ON public.parties FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_parties BEFORE UPDATE ON public.parties FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
