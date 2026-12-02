CREATE TRIGGER audit_supplier_payee_confirmations AFTER INSERT OR DELETE ON public.supplier_payee_confirmations FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();
