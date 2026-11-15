CREATE TRIGGER assert_webhook_delivery_company_match BEFORE INSERT ON public.webhook_deliveries FOR EACH ROW EXECUTE FUNCTION public.assert_webhook_delivery_company_match();

CREATE TRIGGER block_webhook_delivery_terminal_delete BEFORE DELETE ON public.webhook_deliveries FOR EACH ROW EXECUTE FUNCTION public.block_webhook_delivery_terminal_delete();

CREATE TRIGGER enforce_webhook_delivery_immutability BEFORE UPDATE ON public.webhook_deliveries FOR EACH ROW EXECUTE FUNCTION public.enforce_webhook_delivery_immutability();

CREATE TRIGGER webhook_deliveries_updated_at BEFORE UPDATE ON public.webhook_deliveries FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
