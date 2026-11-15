CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.invoice_payments FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER cash_transaction_anchor_guard BEFORE INSERT OR UPDATE ON public.invoice_payments FOR EACH ROW EXECUTE FUNCTION public.guard_cash_transaction_anchor();

CREATE TRIGGER enforce_payment_company_consistency BEFORE INSERT OR UPDATE OF company_id, invoice_id ON public.invoice_payments FOR EACH ROW EXECUTE FUNCTION public.enforce_payment_company_consistency();

CREATE TRIGGER update_invoice_payments_updated_at BEFORE UPDATE ON public.invoice_payments FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
