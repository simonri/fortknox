CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.dimensions FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_dimensions AFTER INSERT OR DELETE OR UPDATE ON public.dimensions FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER dimensions_updated_at BEFORE UPDATE ON public.dimensions FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER enforce_dimension_registry_guards BEFORE DELETE OR UPDATE ON public.dimensions FOR EACH ROW EXECUTE FUNCTION public.enforce_dimension_registry_guards();
