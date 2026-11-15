CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.sales_orders FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_sales_orders AFTER INSERT OR DELETE OR UPDATE ON public.sales_orders FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_sales_orders BEFORE UPDATE ON public.sales_orders FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER trg_sales_orders_source_guard BEFORE INSERT OR UPDATE OF status, source_invoice_id ON public.sales_orders FOR EACH ROW EXECUTE FUNCTION public.sales_orders_source_guard();
