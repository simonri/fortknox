CREATE TRIGGER collection_payment_forward_shape_guard BEFORE INSERT OR UPDATE ON public.collection_payment_forwards FOR EACH ROW EXECUTE FUNCTION public.collection_payment_forward_shape_guard();

CREATE TRIGGER collection_payment_forwards_updated_at BEFORE UPDATE ON public.collection_payment_forwards FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
