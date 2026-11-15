CREATE TRIGGER invoice_inbox_items_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.invoice_inbox_items FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER invoice_inbox_items_updated_at BEFORE UPDATE ON public.invoice_inbox_items FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
