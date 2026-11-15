CREATE TRIGGER audit_sie_completed_chunk AFTER UPDATE ON public.sie_import_chunks FOR EACH ROW EXECUTE FUNCTION public.audit_sie_completed_chunk();

CREATE TRIGGER sie_chunks_updated_at BEFORE UPDATE ON public.sie_import_chunks FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
