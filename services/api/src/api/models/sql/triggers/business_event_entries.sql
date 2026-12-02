CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.business_event_entries FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER business_event_entries_append_only BEFORE DELETE OR UPDATE ON public.business_event_entries FOR EACH ROW EXECUTE FUNCTION public.business_events_append_only();

CREATE TRIGGER business_event_entries_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.business_event_entries FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER business_event_entries_guard BEFORE INSERT ON public.business_event_entries FOR EACH ROW EXECUTE FUNCTION public.business_event_entries_guard();
