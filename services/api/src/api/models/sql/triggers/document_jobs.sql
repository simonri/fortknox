CREATE TRIGGER document_jobs_updated_at BEFORE UPDATE ON public.document_jobs FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
