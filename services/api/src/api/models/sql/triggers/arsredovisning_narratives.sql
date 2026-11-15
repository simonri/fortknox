CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.arsredovisning_narratives FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER arsredovisning_narratives_updated_at BEFORE UPDATE ON public.arsredovisning_narratives FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
