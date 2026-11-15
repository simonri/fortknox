CREATE TRIGGER payment_match_log_no_delete BEFORE DELETE ON public.payment_match_log FOR EACH ROW EXECUTE FUNCTION public.payment_match_log_immutable();

CREATE TRIGGER payment_match_log_no_update BEFORE UPDATE ON public.payment_match_log FOR EACH ROW EXECUTE FUNCTION public.payment_match_log_immutable();
