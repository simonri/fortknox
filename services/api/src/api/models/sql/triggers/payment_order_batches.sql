CREATE TRIGGER audit_payment_order_batches AFTER INSERT OR DELETE OR UPDATE ON public.payment_order_batches FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER enforce_payment_order_batch_lifecycle BEFORE UPDATE ON public.payment_order_batches FOR EACH ROW EXECUTE FUNCTION public.enforce_payment_order_batch_lifecycle();

CREATE TRIGGER set_updated_at_payment_order_batches BEFORE UPDATE ON public.payment_order_batches FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
