CREATE TRIGGER set_updated_at_connector_keys BEFORE UPDATE ON public.connector_keys FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
