CREATE TRIGGER bank_configuration_writer_guard BEFORE INSERT OR DELETE OR UPDATE ON public.bank_connections FOR EACH ROW EXECUTE FUNCTION public.guard_bank_configuration_writer();

CREATE TRIGGER bank_connections_aggregator_immutable BEFORE UPDATE OF aggregator ON public.bank_connections FOR EACH ROW EXECUTE FUNCTION public.guard_bank_connection_aggregator();

CREATE TRIGGER bank_connections_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.bank_connections FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER bank_connections_updated_at BEFORE UPDATE ON public.bank_connections FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER bank_provider_session_claim_guard BEFORE INSERT OR DELETE OR UPDATE ON public.bank_connections FOR EACH ROW EXECUTE FUNCTION public.guard_bank_provider_session_claim();
