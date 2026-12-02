CREATE TRIGGER update_bank_connection_psus_updated_at BEFORE UPDATE ON public.bank_connection_psus FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
