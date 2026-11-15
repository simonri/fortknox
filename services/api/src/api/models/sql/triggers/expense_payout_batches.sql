CREATE TRIGGER audit_expense_payout_batches AFTER INSERT OR DELETE OR UPDATE ON public.expense_payout_batches FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_expense_payout_batches BEFORE UPDATE ON public.expense_payout_batches FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
