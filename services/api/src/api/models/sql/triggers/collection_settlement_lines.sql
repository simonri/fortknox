CREATE TRIGGER collection_settlement_line_shape_guard BEFORE INSERT OR UPDATE ON public.collection_settlement_lines FOR EACH ROW EXECUTE FUNCTION public.collection_settlement_line_shape_guard();

CREATE TRIGGER collection_settlement_lines_updated_at BEFORE UPDATE ON public.collection_settlement_lines FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
