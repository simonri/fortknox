CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.invoices FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER check_credit_note_total_within_original BEFORE INSERT OR UPDATE ON public.invoices FOR EACH ROW WHEN ((new.credited_invoice_id IS NOT NULL)) EXECUTE FUNCTION public.enforce_credit_note_total_within_original();

CREATE TRIGGER invoices_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.invoices FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER invoices_updated_at BEFORE UPDATE ON public.invoices FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER trg_invoices_converted_source_guard BEFORE INSERT OR UPDATE OF status, converted_from_id ON public.invoices FOR EACH ROW EXECUTE FUNCTION public.invoices_converted_source_guard();

CREATE TRIGGER trg_invoices_quote_decision_guard BEFORE UPDATE OF quote_status ON public.invoices FOR EACH ROW EXECUTE FUNCTION public.invoices_quote_decision_guard();
