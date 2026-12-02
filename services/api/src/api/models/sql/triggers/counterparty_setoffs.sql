CREATE TRIGGER audit_counterparty_setoffs AFTER INSERT OR DELETE OR UPDATE ON public.counterparty_setoffs FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER counterparty_setoffs_guard BEFORE DELETE OR UPDATE ON public.counterparty_setoffs FOR EACH ROW EXECUTE FUNCTION public.counterparty_setoffs_guard();

CREATE TRIGGER set_updated_at_counterparty_setoffs BEFORE UPDATE ON public.counterparty_setoffs FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
