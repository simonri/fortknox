CREATE TRIGGER migration_source_records_audit AFTER INSERT OR DELETE OR UPDATE ON public.migration_source_records FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER migration_source_records_updated BEFORE UPDATE ON public.migration_source_records FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
