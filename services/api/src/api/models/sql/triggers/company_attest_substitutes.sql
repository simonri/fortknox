CREATE TRIGGER audit_company_attest_substitutes AFTER INSERT OR DELETE OR UPDATE ON public.company_attest_substitutes FOR EACH ROW EXECUTE FUNCTION public.audit_company_attest_substitutes();
