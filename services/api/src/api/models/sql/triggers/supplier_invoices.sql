CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.supplier_invoices FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_supplier_invoices AFTER INSERT OR DELETE OR UPDATE ON public.supplier_invoices FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER clear_supplier_invoice_bank_entered BEFORE UPDATE OF paid_amount, status ON public.supplier_invoices FOR EACH ROW EXECUTE FUNCTION public.clear_supplier_invoice_bank_entered();

CREATE TRIGGER set_updated_at_supplier_invoices BEFORE UPDATE ON public.supplier_invoices FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER supplier_invoices_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.supplier_invoices FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();
