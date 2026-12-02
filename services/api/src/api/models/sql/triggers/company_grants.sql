CREATE TRIGGER company_grants_immutable BEFORE DELETE OR UPDATE ON public.company_grants FOR EACH ROW EXECUTE FUNCTION public.company_grants_immutable();

CREATE TRIGGER set_updated_at_company_grants BEFORE UPDATE ON public.company_grants FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
