CREATE TRIGGER audit_party_identities AFTER INSERT OR DELETE OR UPDATE ON public.party_identities FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_party_identities BEFORE UPDATE ON public.party_identities FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
