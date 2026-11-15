CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.supplier_invoice_items FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role_via_parent('supplier_invoices', 'supplier_invoice_id');

CREATE TRIGGER audit_supplier_invoice_items AFTER INSERT OR DELETE OR UPDATE ON public.supplier_invoice_items FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();
