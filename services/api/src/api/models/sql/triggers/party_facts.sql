CREATE TRIGGER audit_party_facts AFTER INSERT OR DELETE OR UPDATE ON public.party_facts FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_party_facts BEFORE UPDATE ON public.party_facts FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
