CREATE TRIGGER collection_sweep_hit_shape_guard BEFORE INSERT OR UPDATE ON public.collection_sweep_hits FOR EACH ROW EXECUTE FUNCTION public.collection_sweep_hit_shape_guard();

CREATE TRIGGER collection_sweep_hits_updated_at BEFORE UPDATE ON public.collection_sweep_hits FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
