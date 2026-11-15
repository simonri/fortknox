CREATE TRIGGER update_skatteverket_tokens_updated_at BEFORE UPDATE ON public.skatteverket_tokens FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
