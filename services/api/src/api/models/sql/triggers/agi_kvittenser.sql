CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.agi_kvittenser FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER agi_kvittenser_append_only BEFORE DELETE OR UPDATE ON public.agi_kvittenser FOR EACH ROW EXECUTE FUNCTION public.agi_kvittenser_append_only();

CREATE TRIGGER agi_kvittenser_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.agi_kvittenser FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();
