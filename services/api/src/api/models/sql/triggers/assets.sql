CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.assets FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER assets_updated_at BEFORE UPDATE ON public.assets FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER audit_asset_own_development AFTER UPDATE OF own_development ON public.assets FOR EACH ROW WHEN ((old.own_development IS DISTINCT FROM new.own_development)) EXECUTE FUNCTION public.audit_asset_own_development();

CREATE TRIGGER enforce_asset_opening_after_depreciation BEFORE UPDATE OF opening_accumulated_depreciation, opening_depreciation_date ON public.assets FOR EACH ROW WHEN (((old.opening_accumulated_depreciation IS DISTINCT FROM new.opening_accumulated_depreciation) OR (old.opening_depreciation_date IS DISTINCT FROM new.opening_depreciation_date))) EXECUTE FUNCTION public.enforce_asset_opening_after_depreciation();

CREATE TRIGGER enforce_asset_post_disposal_immutability BEFORE UPDATE ON public.assets FOR EACH ROW EXECUTE FUNCTION public.enforce_asset_post_disposal_immutability();

CREATE TRIGGER enforce_asset_start_after_posting BEFORE UPDATE OF depreciation_start_date ON public.assets FOR EACH ROW EXECUTE FUNCTION public.enforce_asset_start_after_posting();

CREATE TRIGGER enforce_ordinary_asset_depreciation_method BEFORE INSERT OR UPDATE ON public.assets FOR EACH ROW EXECUTE FUNCTION public.enforce_ordinary_asset_depreciation_method();

CREATE TRIGGER guard_asset_components_projection BEFORE INSERT OR UPDATE ON public.assets FOR EACH ROW EXECUTE FUNCTION public.guard_asset_components_projection();

CREATE TRIGGER set_asset_tax_plan_applies_from BEFORE INSERT OR UPDATE OF tax_depreciation_rate, tax_depreciation_from, tax_primary_allowance, tax_plan_applies_from ON public.assets FOR EACH ROW EXECUTE FUNCTION public.set_asset_tax_plan_applies_from();
