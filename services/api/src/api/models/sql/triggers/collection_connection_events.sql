CREATE TRIGGER collection_connection_events_immutable BEFORE DELETE OR UPDATE ON public.collection_connection_events FOR EACH ROW EXECUTE FUNCTION public.collection_connection_events_immutable();
