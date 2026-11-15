CREATE TRIGGER sandbox_seed_attempts_updated_at BEFORE UPDATE ON public.sandbox_seed_attempts FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
