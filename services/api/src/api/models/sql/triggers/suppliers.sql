CREATE TRIGGER audit_suppliers AFTER INSERT OR DELETE OR UPDATE ON public.suppliers FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_suppliers BEFORE UPDATE ON public.suppliers FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER suppliers_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.suppliers FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER suppliers_link_party BEFORE INSERT OR UPDATE OF party_id, name, org_number, supplier_type ON public.suppliers FOR EACH ROW EXECUTE FUNCTION public.link_party_on_role_write();
