CREATE TRIGGER enforce_peppol_delivery_evidence_append_only BEFORE DELETE OR UPDATE ON public.peppol_delivery_evidence FOR EACH ROW EXECUTE FUNCTION public.enforce_peppol_append_only();

CREATE TRIGGER enforce_peppol_evidence_document_hash BEFORE INSERT ON public.peppol_delivery_evidence FOR EACH ROW EXECUTE FUNCTION public.enforce_peppol_evidence_document_hash();
