CREATE TRIGGER set_updated_at_pending_operation_sequences BEFORE UPDATE ON public.pending_operation_sequences FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
