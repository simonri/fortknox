CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.inventory_counts FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_inventory_counts AFTER INSERT OR DELETE OR UPDATE ON public.inventory_counts FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER inventory_counts_guard BEFORE DELETE OR UPDATE ON public.inventory_counts FOR EACH ROW EXECUTE FUNCTION public.inventory_counts_guard();

CREATE TRIGGER set_updated_at_inventory_counts BEFORE UPDATE ON public.inventory_counts FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
