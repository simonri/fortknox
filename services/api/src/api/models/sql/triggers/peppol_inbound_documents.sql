CREATE TRIGGER enforce_peppol_inbound_immutability BEFORE DELETE OR UPDATE ON public.peppol_inbound_documents FOR EACH ROW EXECUTE FUNCTION public.enforce_peppol_inbound_immutability();

CREATE TRIGGER set_peppol_inbound_documents_updated_at BEFORE UPDATE ON public.peppol_inbound_documents FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
