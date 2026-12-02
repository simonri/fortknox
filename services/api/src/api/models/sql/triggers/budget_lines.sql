CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.budget_lines FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_budget_lines AFTER INSERT OR DELETE OR UPDATE ON public.budget_lines FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER enforce_budget_line_month BEFORE INSERT OR UPDATE OF budget_id, month, amount ON public.budget_lines FOR EACH ROW EXECUTE FUNCTION public.enforce_budget_line_month();

CREATE TRIGGER set_updated_at_budget_lines BEFORE UPDATE ON public.budget_lines FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
