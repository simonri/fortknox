CREATE TRIGGER audit_annual_report_validation_runs AFTER INSERT OR DELETE OR UPDATE ON public.annual_report_validation_runs FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER validate_annual_report_validation_company_links BEFORE INSERT OR UPDATE ON public.annual_report_validation_runs FOR EACH ROW EXECUTE FUNCTION public.validate_annual_report_company_links();
