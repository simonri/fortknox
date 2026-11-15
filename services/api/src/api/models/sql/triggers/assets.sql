CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.assets FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER assets_updated_at BEFORE UPDATE ON public.assets FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER enforce_asset_opening_after_depreciation BEFORE UPDATE OF opening_accumulated_depreciation, opening_depreciation_date ON public.assets FOR EACH ROW WHEN (((old.opening_accumulated_depreciation IS DISTINCT FROM new.opening_accumulated_depreciation) OR (old.opening_depreciation_date IS DISTINCT FROM new.opening_depreciation_date))) EXECUTE FUNCTION public.enforce_asset_opening_after_depreciation();

CREATE TRIGGER enforce_asset_post_disposal_immutability BEFORE UPDATE ON public.assets FOR EACH ROW EXECUTE FUNCTION public.enforce_asset_post_disposal_immutability();

CREATE TRIGGER enforce_ordinary_asset_depreciation_method BEFORE INSERT OR UPDATE ON public.assets FOR EACH ROW EXECUTE FUNCTION public.enforce_ordinary_asset_depreciation_method();
