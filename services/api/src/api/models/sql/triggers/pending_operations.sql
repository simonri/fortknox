CREATE TRIGGER pending_operations_immutability BEFORE UPDATE ON public.pending_operations FOR EACH ROW EXECUTE FUNCTION public.enforce_pending_operations_immutability();

CREATE TRIGGER pending_operations_input_frozen BEFORE UPDATE ON public.pending_operations FOR EACH ROW EXECUTE FUNCTION public.enforce_pending_operations_input_frozen();

CREATE TRIGGER pending_operations_no_delete BEFORE DELETE ON public.pending_operations FOR EACH ROW EXECUTE FUNCTION public.enforce_pending_operations_no_delete();

CREATE TRIGGER pending_operations_updated_at BEFORE UPDATE ON public.pending_operations FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
