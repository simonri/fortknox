CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.company_portals FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_company_portals AFTER INSERT OR DELETE OR UPDATE ON public.company_portals FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER company_portals_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.company_portals FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER set_updated_at_company_portals BEFORE UPDATE ON public.company_portals FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
