CREATE TRIGGER customers_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.customers FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER customers_link_party BEFORE INSERT OR UPDATE OF party_id, name, org_number, customer_type ON public.customers FOR EACH ROW EXECUTE FUNCTION public.link_party_on_role_write();

CREATE TRIGGER customers_updated_at BEFORE UPDATE ON public.customers FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
