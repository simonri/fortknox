CREATE TRIGGER migration_jobs_updated BEFORE UPDATE ON public.migration_jobs FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
