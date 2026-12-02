CREATE TRIGGER collection_case_event_company_guard BEFORE INSERT ON public.collection_case_events FOR EACH ROW EXECUTE FUNCTION public.collection_case_event_company_guard();

CREATE TRIGGER collection_case_events_immutable BEFORE DELETE OR UPDATE ON public.collection_case_events FOR EACH ROW EXECUTE FUNCTION public.collection_case_events_immutable();
