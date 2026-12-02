CREATE TRIGGER autogiro_mandates_refresh_drafts AFTER INSERT OR UPDATE OF status, customer_id ON public.autogiro_mandates FOR EACH ROW EXECUTE FUNCTION public.autogiro_mandates_refresh_drafts();

CREATE TRIGGER autogiro_mandates_updated_at BEFORE UPDATE ON public.autogiro_mandates FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
