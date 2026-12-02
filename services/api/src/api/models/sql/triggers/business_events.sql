CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.business_events FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER business_events_append_only BEFORE DELETE OR UPDATE ON public.business_events FOR EACH ROW EXECUTE FUNCTION public.business_events_append_only();

CREATE TRIGGER business_events_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.business_events FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();
