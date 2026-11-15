CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.sales_order_items FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER enforce_sales_order_item_quantity_floor BEFORE UPDATE OF quantity ON public.sales_order_items FOR EACH ROW EXECUTE FUNCTION public.enforce_sales_order_item_quantity_floor();

CREATE TRIGGER sales_order_completion_from_order_items AFTER INSERT OR DELETE OR UPDATE OF quantity, line_type ON public.sales_order_items FOR EACH ROW EXECUTE FUNCTION public.sales_order_completion_from_order_items();

CREATE TRIGGER set_updated_at_sales_order_items BEFORE UPDATE ON public.sales_order_items FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
