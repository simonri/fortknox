CREATE TRIGGER asset_value_adjustments_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.asset_value_adjustments FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER guard_asset_value_adjustments BEFORE DELETE OR UPDATE ON public.asset_value_adjustments FOR EACH ROW EXECUTE FUNCTION public.guard_asset_value_adjustments();
