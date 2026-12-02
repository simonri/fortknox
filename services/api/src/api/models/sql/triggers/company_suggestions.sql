CREATE TRIGGER set_updated_at_company_suggestions BEFORE UPDATE ON public.company_suggestions FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
