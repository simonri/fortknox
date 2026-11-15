CREATE TRIGGER audit_counterparty_aliases AFTER INSERT OR DELETE OR UPDATE ON public.counterparty_aliases FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_counterparty_aliases BEFORE UPDATE ON public.counterparty_aliases FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
