CREATE TRIGGER guard_sie_repair_item BEFORE INSERT OR DELETE OR UPDATE ON public.sie_duplicate_repair_items FOR EACH ROW EXECUTE FUNCTION public.guard_sie_repair_item();

CREATE TRIGGER sie_repair_items_updated_at BEFORE UPDATE ON public.sie_duplicate_repair_items FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
