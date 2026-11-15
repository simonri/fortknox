CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.dimension_values FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_dimension_values AFTER INSERT OR DELETE OR UPDATE ON public.dimension_values FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER dimension_values_updated_at BEFORE UPDATE ON public.dimension_values FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER enforce_dimension_value_identity BEFORE UPDATE ON public.dimension_values FOR EACH ROW EXECUTE FUNCTION public.enforce_dimension_value_identity();

CREATE TRIGGER enforce_dimension_value_retention BEFORE DELETE ON public.dimension_values FOR EACH ROW EXECUTE FUNCTION public.enforce_dimension_value_retention();
