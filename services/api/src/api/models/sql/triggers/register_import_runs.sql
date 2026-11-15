CREATE TRIGGER set_updated_at_register_import_runs BEFORE UPDATE ON public.register_import_runs FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
