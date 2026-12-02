CREATE TRIGGER audit_invoice_underlag AFTER INSERT OR DELETE ON public.invoice_underlag FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER guard_invoice_underlag BEFORE INSERT OR UPDATE ON public.invoice_underlag FOR EACH ROW EXECUTE FUNCTION public.guard_invoice_underlag();
