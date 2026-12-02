CREATE TRIGGER audit_invoice_attachments AFTER INSERT OR DELETE ON public.invoice_attachments FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER guard_invoice_attachment BEFORE INSERT OR DELETE OR UPDATE ON public.invoice_attachments FOR EACH ROW EXECUTE FUNCTION public.guard_invoice_attachment();
