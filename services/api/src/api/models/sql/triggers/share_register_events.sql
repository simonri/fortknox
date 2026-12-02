CREATE CONSTRAINT TRIGGER share_register_events_validate AFTER INSERT ON public.share_register_events DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.share_register_events_validate();

CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.share_register_events FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_share_register_events AFTER INSERT OR DELETE OR UPDATE ON public.share_register_events FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER share_register_events_append_only BEFORE DELETE OR UPDATE ON public.share_register_events FOR EACH ROW EXECUTE FUNCTION public.share_register_events_append_only();

CREATE TRIGGER share_register_events_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.share_register_events FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER share_register_events_number BEFORE INSERT ON public.share_register_events FOR EACH ROW EXECUTE FUNCTION public.share_register_events_number();
