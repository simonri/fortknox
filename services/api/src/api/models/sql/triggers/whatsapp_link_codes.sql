CREATE TRIGGER whatsapp_link_codes_updated_at BEFORE UPDATE ON public.whatsapp_link_codes FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
