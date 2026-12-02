CREATE TRIGGER audit_vat_momsredovisning_marks AFTER INSERT OR DELETE ON public.vat_momsredovisning_marks FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();
