CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.securities_and_contingencies FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_securities_and_contingencies AFTER INSERT OR DELETE OR UPDATE ON public.securities_and_contingencies FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_securities_and_contingencies BEFORE UPDATE ON public.securities_and_contingencies FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
