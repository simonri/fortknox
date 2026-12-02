CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.supplier_payment_batch_items FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_supplier_payment_batch_items AFTER INSERT OR DELETE OR UPDATE ON public.supplier_payment_batch_items FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER refuse_batch_item_for_invoice_in_payment BEFORE INSERT ON public.supplier_payment_batch_items FOR EACH ROW EXECUTE FUNCTION public.refuse_batch_item_for_invoice_in_payment();
