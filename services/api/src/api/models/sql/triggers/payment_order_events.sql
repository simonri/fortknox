CREATE TRIGGER guard_payment_order_event_change BEFORE DELETE OR UPDATE ON public.payment_order_events FOR EACH ROW EXECUTE FUNCTION public.guard_payment_order_event_change();

CREATE TRIGGER refuse_payment_order_events_truncate BEFORE TRUNCATE ON public.payment_order_events FOR EACH STATEMENT EXECUTE FUNCTION public.refuse_payment_order_truncate();
