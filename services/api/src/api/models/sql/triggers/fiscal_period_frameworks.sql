CREATE TRIGGER audit_fiscal_period_frameworks AFTER INSERT OR DELETE OR UPDATE ON public.fiscal_period_frameworks FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_fiscal_period_frameworks BEFORE UPDATE ON public.fiscal_period_frameworks FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
