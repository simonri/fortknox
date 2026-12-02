CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.ku20_specification_numbers FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER ku20_specification_numbers_block_migration_reset_source_mutatio BEFORE INSERT OR DELETE OR UPDATE ON public.ku20_specification_numbers FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();
