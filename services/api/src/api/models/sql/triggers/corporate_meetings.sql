CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.corporate_meetings FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_corporate_meetings AFTER INSERT OR DELETE OR UPDATE ON public.corporate_meetings FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER corporate_meetings_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.corporate_meetings FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER corporate_meetings_guard BEFORE INSERT OR DELETE OR UPDATE ON public.corporate_meetings FOR EACH ROW EXECUTE FUNCTION public.corporate_meetings_guard();

CREATE TRIGGER set_updated_at_corporate_meetings BEFORE UPDATE ON public.corporate_meetings FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
