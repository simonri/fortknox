CREATE TRIGGER booking_template_embeddings_updated_at BEFORE UPDATE ON public.booking_template_embeddings FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
