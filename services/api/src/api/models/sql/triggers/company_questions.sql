CREATE TRIGGER set_updated_at_company_questions BEFORE UPDATE ON public.company_questions FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
