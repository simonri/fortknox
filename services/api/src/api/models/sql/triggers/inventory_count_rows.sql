CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.inventory_count_rows FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_inventory_count_rows AFTER INSERT OR DELETE OR UPDATE ON public.inventory_count_rows FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER inventory_count_rows_guard BEFORE INSERT OR DELETE OR UPDATE ON public.inventory_count_rows FOR EACH ROW EXECUTE FUNCTION public.inventory_count_rows_guard();

CREATE TRIGGER set_updated_at_inventory_count_rows BEFORE UPDATE ON public.inventory_count_rows FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
