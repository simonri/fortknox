CREATE TRIGGER audit_collection_settlement_decision AFTER UPDATE ON public.collection_settlements FOR EACH ROW WHEN ((((new.status = 'ignored'::text) AND (old.status IS DISTINCT FROM 'ignored'::text)) OR ((new.duplicate_cleared_at IS NOT NULL) AND (old.duplicate_cleared_at IS NULL)))) EXECUTE FUNCTION public.audit_collection_settlement_decision();

CREATE TRIGGER collection_settlement_shape_guard BEFORE INSERT OR UPDATE ON public.collection_settlements FOR EACH ROW EXECUTE FUNCTION public.collection_settlement_shape_guard();

CREATE TRIGGER collection_settlements_updated_at BEFORE UPDATE ON public.collection_settlements FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
