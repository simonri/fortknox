CREATE TRIGGER set_updated_at_transaction_assistant_reads BEFORE UPDATE ON public.transaction_assistant_reads FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
