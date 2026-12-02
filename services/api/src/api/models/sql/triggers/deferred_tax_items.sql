CREATE TRIGGER deferred_tax_items_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.deferred_tax_items FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER guard_deferred_tax_items BEFORE DELETE OR UPDATE ON public.deferred_tax_items FOR EACH ROW EXECUTE FUNCTION public.guard_deferred_tax_items();
