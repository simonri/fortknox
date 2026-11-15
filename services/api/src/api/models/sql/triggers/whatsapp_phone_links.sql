CREATE TRIGGER whatsapp_phone_links_updated_at BEFORE UPDATE ON public.whatsapp_phone_links FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
