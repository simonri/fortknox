CREATE TRIGGER audit_fiscal_period_tax_adjustments AFTER INSERT OR DELETE OR UPDATE ON public.fiscal_period_tax_adjustments FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER guard_fiscal_period_tax_adjustments BEFORE INSERT OR DELETE OR UPDATE ON public.fiscal_period_tax_adjustments FOR EACH ROW EXECUTE FUNCTION public.guard_fiscal_period_tax_adjustment();

CREATE TRIGGER set_updated_at_fiscal_period_tax_adjustments BEFORE UPDATE ON public.fiscal_period_tax_adjustments FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
