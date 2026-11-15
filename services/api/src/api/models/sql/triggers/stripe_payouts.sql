CREATE TRIGGER set_updated_at_stripe_payouts BEFORE UPDATE ON public.stripe_payouts FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER stripe_payouts_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.stripe_payouts FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();
