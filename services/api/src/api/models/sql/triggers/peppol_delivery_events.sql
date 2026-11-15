CREATE TRIGGER enforce_peppol_delivery_events_append_only BEFORE DELETE OR UPDATE ON public.peppol_delivery_events FOR EACH ROW EXECUTE FUNCTION public.enforce_peppol_append_only();
