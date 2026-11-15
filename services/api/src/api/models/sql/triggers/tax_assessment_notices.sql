CREATE TRIGGER audit_tax_assessment_notices AFTER INSERT OR DELETE OR UPDATE ON public.tax_assessment_notices FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER enforce_tax_assessment_notice_attribution BEFORE UPDATE OF user_id ON public.tax_assessment_notices FOR EACH ROW EXECUTE FUNCTION public.enforce_tax_assessment_notice_attribution();

CREATE TRIGGER set_updated_at_tax_assessment_notices BEFORE UPDATE ON public.tax_assessment_notices FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
