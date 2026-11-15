CREATE TRIGGER document_integrity_checks_no_update BEFORE UPDATE ON public.document_integrity_checks FOR EACH ROW EXECUTE FUNCTION public.document_integrity_check_immutable();
