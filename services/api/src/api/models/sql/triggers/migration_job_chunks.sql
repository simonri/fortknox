CREATE TRIGGER migration_job_chunks_updated BEFORE UPDATE ON public.migration_job_chunks FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
