CREATE TRIGGER update_bank_transaction_parts_updated_at BEFORE UPDATE ON public.bank_transaction_parts FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
