CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.agi_declarations FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER agi_declarations_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.agi_declarations FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER agi_updated_at BEFORE UPDATE ON public.agi_declarations FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
