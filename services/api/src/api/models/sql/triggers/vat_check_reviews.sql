CREATE TRIGGER audit_vat_check_reviews AFTER INSERT OR DELETE ON public.vat_check_reviews FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();
