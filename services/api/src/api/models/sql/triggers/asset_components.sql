CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.asset_components FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER asset_components_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.asset_components FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER asset_components_updated_at BEFORE UPDATE ON public.asset_components FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER audit_asset_component_derecognition AFTER UPDATE ON public.asset_components FOR EACH ROW WHEN ((old.derecognised_at IS DISTINCT FROM new.derecognised_at)) EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER guard_asset_components BEFORE INSERT OR DELETE OR UPDATE ON public.asset_components FOR EACH ROW EXECUTE FUNCTION public.guard_asset_components();

CREATE TRIGGER guard_asset_components_impairment BEFORE INSERT OR UPDATE OF derecognised_at ON public.asset_components FOR EACH ROW EXECUTE FUNCTION public.guard_asset_components_impairment();

CREATE TRIGGER guard_transition_split_components BEFORE DELETE OR UPDATE ON public.asset_components FOR EACH ROW EXECUTE FUNCTION public.guard_transition_split_components();

CREATE TRIGGER sync_asset_components_projection AFTER INSERT OR DELETE OR UPDATE ON public.asset_components FOR EACH ROW EXECUTE FUNCTION public.sync_asset_components_projection();
