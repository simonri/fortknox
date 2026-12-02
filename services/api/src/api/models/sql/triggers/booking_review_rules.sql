CREATE TRIGGER booking_review_rules_immutable BEFORE DELETE OR UPDATE ON public.booking_review_rules FOR EACH ROW EXECUTE FUNCTION public.booking_review_rules_immutable();

CREATE TRIGGER set_updated_at_booking_review_rules BEFORE UPDATE ON public.booking_review_rules FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
