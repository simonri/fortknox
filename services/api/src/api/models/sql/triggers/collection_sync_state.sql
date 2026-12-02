CREATE TRIGGER collection_sync_state_updated_at BEFORE UPDATE ON public.collection_sync_state FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
