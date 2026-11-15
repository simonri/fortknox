CREATE TRIGGER enforce_peppol_delivery_immutability BEFORE DELETE OR UPDATE ON public.peppol_deliveries FOR EACH ROW EXECUTE FUNCTION public.enforce_peppol_delivery_immutability();

CREATE TRIGGER enforce_peppol_delivery_payload_hash BEFORE INSERT ON public.peppol_deliveries FOR EACH ROW EXECUTE FUNCTION public.enforce_peppol_delivery_payload_hash();

CREATE TRIGGER enforce_peppol_delivery_retention_basis BEFORE INSERT ON public.peppol_deliveries FOR EACH ROW EXECUTE FUNCTION public.enforce_peppol_delivery_retention_basis();
