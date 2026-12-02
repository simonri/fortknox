CREATE TRIGGER set_updated_at_vendor_logos BEFORE UPDATE ON public.vendor_logos FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
