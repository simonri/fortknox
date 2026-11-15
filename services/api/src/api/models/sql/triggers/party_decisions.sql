CREATE TRIGGER audit_party_decisions AFTER INSERT OR DELETE OR UPDATE ON public.party_decisions FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();
