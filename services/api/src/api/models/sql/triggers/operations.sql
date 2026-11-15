CREATE TRIGGER block_operation_terminal_delete BEFORE DELETE ON public.operations FOR EACH ROW EXECUTE FUNCTION public.block_operation_terminal_delete();

CREATE TRIGGER enforce_operation_immutability BEFORE UPDATE ON public.operations FOR EACH ROW EXECUTE FUNCTION public.enforce_operation_immutability();

CREATE TRIGGER operations_updated_at BEFORE UPDATE ON public.operations FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
