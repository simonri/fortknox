CREATE TRIGGER update_bank_session_revocation_timestamp BEFORE UPDATE ON public.bank_session_revocations FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
