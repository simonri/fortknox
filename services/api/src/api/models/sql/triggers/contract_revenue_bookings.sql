CREATE TRIGGER contract_revenue_bookings_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.contract_revenue_bookings FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER guard_contract_revenue_bookings BEFORE DELETE OR UPDATE ON public.contract_revenue_bookings FOR EACH ROW EXECUTE FUNCTION public.guard_contract_revenue_bookings();
