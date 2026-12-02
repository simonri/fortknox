CREATE TRIGGER set_updated_at_company_formations BEFORE UPDATE ON public.company_formations FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
