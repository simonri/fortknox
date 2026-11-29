CREATE TRIGGER set_updated_at BEFORE UPDATE ON public.webhooks FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER webhooks_sync_event_types BEFORE INSERT OR UPDATE OF event_type, event_types ON public.webhooks FOR EACH ROW EXECUTE FUNCTION public.webhooks_sync_event_types();

CREATE TRIGGER webhooks_verification_guard BEFORE INSERT OR UPDATE ON public.webhooks FOR EACH ROW EXECUTE FUNCTION public.webhooks_verification_guard();
