CREATE TRIGGER set_updated_at_stripe_payment_events BEFORE UPDATE ON public.stripe_payment_events FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER stripe_payment_events_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.stripe_payment_events FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();
