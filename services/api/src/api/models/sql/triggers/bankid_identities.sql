CREATE TRIGGER bankid_identities_updated_at BEFORE UPDATE ON public.bankid_identities FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
