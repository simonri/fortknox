CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.invoice_payments FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER block_delete_collected_payment BEFORE DELETE ON public.invoice_payments FOR EACH ROW EXECUTE FUNCTION public.block_delete_collected_payment();

CREATE TRIGGER cash_transaction_anchor_guard BEFORE INSERT OR UPDATE ON public.invoice_payments FOR EACH ROW EXECUTE FUNCTION public.guard_cash_transaction_anchor();

CREATE TRIGGER collection_forward_payment_deleted AFTER DELETE ON public.invoice_payments FOR EACH ROW EXECUTE FUNCTION public.collection_forward_payment_deleted();

CREATE TRIGGER collection_forward_payment_inserted AFTER INSERT ON public.invoice_payments FOR EACH ROW EXECUTE FUNCTION public.collection_forward_payment_inserted();

CREATE TRIGGER enforce_payment_company_consistency BEFORE INSERT OR UPDATE OF company_id, invoice_id ON public.invoice_payments FOR EACH ROW EXECUTE FUNCTION public.enforce_payment_company_consistency();

CREATE TRIGGER guard_collected_payment_source BEFORE UPDATE OF source ON public.invoice_payments FOR EACH ROW EXECUTE FUNCTION public.guard_collected_payment_source();

CREATE TRIGGER guard_kontantmetod_carried_payment_row BEFORE INSERT OR UPDATE OF payment_date, invoice_id ON public.invoice_payments FOR EACH ROW EXECUTE FUNCTION public.guard_kontantmetod_carried_payment_row();

CREATE TRIGGER update_invoice_payments_updated_at BEFORE UPDATE ON public.invoice_payments FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
