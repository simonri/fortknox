CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.finance_lease_postings FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_finance_lease_postings AFTER INSERT OR DELETE OR UPDATE ON public.finance_lease_postings FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();
