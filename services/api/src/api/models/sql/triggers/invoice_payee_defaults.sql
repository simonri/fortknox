CREATE TRIGGER audit_invoice_payee_defaults AFTER INSERT OR DELETE OR UPDATE ON public.invoice_payee_defaults FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER invoice_payee_defaults_updated_at BEFORE UPDATE ON public.invoice_payee_defaults FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
