CREATE TRIGGER usage_statements_updated_at BEFORE UPDATE ON public.usage_statements FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
