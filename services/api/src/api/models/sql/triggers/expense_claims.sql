CREATE TRIGGER audit_expense_claims AFTER INSERT OR DELETE OR UPDATE ON public.expense_claims FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_expense_claims BEFORE UPDATE ON public.expense_claims FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
