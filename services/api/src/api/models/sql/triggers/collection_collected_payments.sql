CREATE TRIGGER collection_collected_payment_shape_guard BEFORE INSERT OR UPDATE ON public.collection_collected_payments FOR EACH ROW EXECUTE FUNCTION public.collection_collected_payment_shape_guard();

CREATE TRIGGER collection_collected_payments_updated_at BEFORE UPDATE ON public.collection_collected_payments FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
