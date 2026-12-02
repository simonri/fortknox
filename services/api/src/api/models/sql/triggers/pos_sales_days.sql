CREATE TRIGGER pos_sales_days_freeze_booked BEFORE UPDATE ON public.pos_sales_days FOR EACH ROW EXECUTE FUNCTION public.pos_sales_days_freeze_booked();

CREATE TRIGGER set_updated_at_pos_sales_days BEFORE UPDATE ON public.pos_sales_days FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
