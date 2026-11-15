CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.invoice_items FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role_via_parent('invoices', 'invoice_id');

CREATE TRIGGER enforce_sales_order_item_invoiced_qty BEFORE INSERT OR UPDATE OF quantity, sales_order_item_id, invoice_id ON public.invoice_items FOR EACH ROW EXECUTE FUNCTION public.enforce_sales_order_item_invoiced_qty();

CREATE TRIGGER sales_order_completion_from_invoice_items AFTER INSERT OR DELETE OR UPDATE ON public.invoice_items FOR EACH ROW EXECUTE FUNCTION public.sales_order_completion_from_invoice_items();
