CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.account_dimension_rules FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_account_dimension_rules AFTER INSERT OR DELETE OR UPDATE ON public.account_dimension_rules FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_account_dimension_rules BEFORE UPDATE ON public.account_dimension_rules FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
