CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.supplier_payment_batches FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_supplier_payment_batches AFTER INSERT OR DELETE OR UPDATE ON public.supplier_payment_batches FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER enforce_supplier_payment_batch_immutability BEFORE UPDATE ON public.supplier_payment_batches FOR EACH ROW EXECUTE FUNCTION public.enforce_supplier_payment_batch_immutability();

CREATE TRIGGER set_updated_at_supplier_payment_batches BEFORE UPDATE ON public.supplier_payment_batches FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
