CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.invoices FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER block_cancel_invoice_with_open_collection_case BEFORE UPDATE OF status ON public.invoices FOR EACH ROW WHEN (((new.status = 'cancelled'::text) AND (old.status IS DISTINCT FROM 'cancelled'::text))) EXECUTE FUNCTION public.block_cancel_invoice_with_open_collection_case();

CREATE TRIGGER check_credit_note_total_within_original BEFORE INSERT OR UPDATE ON public.invoices FOR EACH ROW WHEN ((new.credited_invoice_id IS NOT NULL)) EXECUTE FUNCTION public.enforce_credit_note_total_within_original();

CREATE TRIGGER collection_forward_credit_note AFTER INSERT OR UPDATE OF status ON public.invoices FOR EACH ROW WHEN ((new.credited_invoice_id IS NOT NULL)) EXECUTE FUNCTION public.collection_forward_credit_note();

CREATE TRIGGER collection_forward_credit_note_deleted AFTER DELETE ON public.invoices FOR EACH ROW WHEN ((old.credited_invoice_id IS NOT NULL)) EXECUTE FUNCTION public.collection_forward_credit_note_deleted();

CREATE TRIGGER guard_invoice_written_off_status BEFORE INSERT OR UPDATE OF status ON public.invoices FOR EACH ROW EXECUTE FUNCTION public.guard_invoice_written_off_status();

CREATE TRIGGER guard_kontantmetod_carry_link BEFORE UPDATE OF journal_entry_id ON public.invoices FOR EACH ROW WHEN (((old.journal_entry_id IS NOT NULL) AND (new.journal_entry_id IS DISTINCT FROM old.journal_entry_id))) EXECUTE FUNCTION public.guard_kontantmetod_carry_link();

CREATE TRIGGER invoices_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.invoices FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER invoices_derive_remaining_amount BEFORE INSERT ON public.invoices FOR EACH ROW EXECUTE FUNCTION public.invoices_derive_remaining_amount();

CREATE TRIGGER invoices_freeze_ore_rounding BEFORE INSERT OR UPDATE OF status, ore_rounding ON public.invoices FOR EACH ROW EXECUTE FUNCTION public.invoices_freeze_ore_rounding();

CREATE TRIGGER invoices_sync_autogiro_payer_number BEFORE INSERT OR UPDATE ON public.invoices FOR EACH ROW EXECUTE FUNCTION public.invoices_sync_autogiro_payer_number();

CREATE TRIGGER invoices_updated_at BEFORE UPDATE ON public.invoices FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER release_webshop_order_on_invoice_cancel AFTER UPDATE OF status ON public.invoices FOR EACH ROW WHEN (((new.status = 'cancelled'::text) AND (old.status IS DISTINCT FROM 'cancelled'::text))) EXECUTE FUNCTION public.release_webshop_order_on_invoice_cancel();

CREATE TRIGGER sales_order_completion_from_invoice_status AFTER UPDATE OF status ON public.invoices FOR EACH ROW EXECUTE FUNCTION public.sales_order_completion_from_invoice_status();

CREATE TRIGGER trg_invoices_converted_source_guard BEFORE INSERT OR UPDATE OF status, converted_from_id ON public.invoices FOR EACH ROW EXECUTE FUNCTION public.invoices_converted_source_guard();

CREATE TRIGGER trg_invoices_number_value_unique BEFORE INSERT OR UPDATE OF invoice_number ON public.invoices FOR EACH ROW EXECUTE FUNCTION public.guard_invoice_number_value();

CREATE TRIGGER trg_invoices_quote_decision_guard BEFORE UPDATE OF quote_status ON public.invoices FOR EACH ROW EXECUTE FUNCTION public.invoices_quote_decision_guard();

CREATE TRIGGER trg_invoices_quote_defaults BEFORE INSERT OR UPDATE ON public.invoices FOR EACH ROW EXECUTE FUNCTION public.invoices_quote_defaults();
