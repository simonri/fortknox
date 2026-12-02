CREATE TRIGGER autogiro_debits_updated_at BEFORE UPDATE ON public.autogiro_debits FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
