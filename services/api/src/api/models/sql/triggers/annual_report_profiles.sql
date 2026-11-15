CREATE TRIGGER annual_report_profiles_updated_at BEFORE UPDATE ON public.annual_report_profiles FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER audit_annual_report_profiles AFTER INSERT OR DELETE OR UPDATE ON public.annual_report_profiles FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER validate_annual_report_profiles_company_links BEFORE INSERT OR UPDATE ON public.annual_report_profiles FOR EACH ROW EXECUTE FUNCTION public.validate_annual_report_company_links();
