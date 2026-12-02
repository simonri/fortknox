CREATE TRIGGER set_updated_at_pos_connections BEFORE UPDATE ON public.pos_connections FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
