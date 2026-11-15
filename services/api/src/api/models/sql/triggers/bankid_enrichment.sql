CREATE TRIGGER set_updated_at_bankid_enrichment BEFORE UPDATE ON public.bankid_enrichment FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
