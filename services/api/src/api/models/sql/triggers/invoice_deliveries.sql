CREATE TRIGGER audit_invoice_delivery_metadata AFTER INSERT OR UPDATE ON public.invoice_deliveries FOR EACH ROW EXECUTE FUNCTION public.write_invoice_delivery_audit();

CREATE TRIGGER enforce_invoice_delivery_delete_immutability BEFORE DELETE ON public.invoice_deliveries FOR EACH ROW EXECUTE FUNCTION public.enforce_invoice_delivery_immutability();

CREATE TRIGGER enforce_invoice_delivery_update_immutability BEFORE UPDATE ON public.invoice_deliveries FOR EACH ROW EXECUTE FUNCTION public.enforce_invoice_delivery_immutability();

CREATE TRIGGER invoice_deliveries_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.invoice_deliveries FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER set_invoice_delivery_retention_expiry BEFORE INSERT ON public.invoice_deliveries FOR EACH ROW EXECUTE FUNCTION public.set_invoice_delivery_retention_expiry();

CREATE TRIGGER set_updated_at_invoice_deliveries BEFORE UPDATE ON public.invoice_deliveries FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER validate_invoice_delivery_tenant BEFORE INSERT OR UPDATE ON public.invoice_deliveries FOR EACH ROW EXECUTE FUNCTION public.validate_invoice_delivery_tenant();
