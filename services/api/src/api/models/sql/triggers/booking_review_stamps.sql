CREATE TRIGGER set_updated_at_booking_review_stamps BEFORE UPDATE ON public.booking_review_stamps FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
