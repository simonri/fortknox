CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.webshop_orders FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER enforce_webshop_order_financial_freeze BEFORE UPDATE ON public.webshop_orders FOR EACH ROW EXECUTE FUNCTION public.enforce_webshop_order_financial_freeze();

CREATE TRIGGER set_updated_at_webshop_orders BEFORE UPDATE ON public.webshop_orders FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER webshop_orders_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.webshop_orders FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();
