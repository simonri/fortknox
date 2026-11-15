CREATE TRIGGER audit_annual_report_versions AFTER INSERT OR DELETE OR UPDATE ON public.annual_report_versions FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER block_annual_report_version_deletion BEFORE DELETE ON public.annual_report_versions FOR EACH ROW EXECUTE FUNCTION public.block_annual_report_version_deletion();

CREATE TRIGGER enforce_annual_report_version_immutability BEFORE UPDATE ON public.annual_report_versions FOR EACH ROW EXECUTE FUNCTION public.enforce_annual_report_version_immutability();

CREATE TRIGGER validate_annual_report_versions_company_links BEFORE INSERT OR UPDATE ON public.annual_report_versions FOR EACH ROW EXECUTE FUNCTION public.validate_annual_report_company_links();
