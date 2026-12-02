CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.supplier_invoice_payments FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER cash_transaction_anchor_guard BEFORE INSERT OR UPDATE ON public.supplier_invoice_payments FOR EACH ROW EXECUTE FUNCTION public.guard_cash_transaction_anchor();

CREATE TRIGGER enforce_payment_company_consistency BEFORE INSERT OR UPDATE OF company_id, supplier_invoice_id ON public.supplier_invoice_payments FOR EACH ROW EXECUTE FUNCTION public.enforce_payment_company_consistency();

CREATE TRIGGER guard_kontantmetod_carried_payment_row BEFORE INSERT OR UPDATE OF payment_date, supplier_invoice_id ON public.supplier_invoice_payments FOR EACH ROW EXECUTE FUNCTION public.guard_kontantmetod_carried_payment_row();

CREATE TRIGGER settle_payment_order_on_supplier_payment AFTER INSERT ON public.supplier_invoice_payments FOR EACH ROW EXECUTE FUNCTION public.settle_payment_order_on_supplier_payment();

CREATE TRIGGER unsettle_payment_order_on_supplier_payment_delete BEFORE DELETE ON public.supplier_invoice_payments FOR EACH ROW EXECUTE FUNCTION public.unsettle_payment_order_on_supplier_payment_delete();
