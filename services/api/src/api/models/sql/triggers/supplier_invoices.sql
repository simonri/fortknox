CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.supplier_invoices FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER assign_self_billing_number BEFORE INSERT ON public.supplier_invoices FOR EACH ROW WHEN (new.is_self_billed) EXECUTE FUNCTION public.assign_self_billing_number();

CREATE TRIGGER audit_supplier_invoices AFTER INSERT OR DELETE OR UPDATE ON public.supplier_invoices FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER cancel_open_payment_orders_for_closed_invoice AFTER UPDATE OF status ON public.supplier_invoices FOR EACH ROW WHEN (((new.status = ANY (ARRAY['paid'::text, 'credited'::text, 'reversed'::text])) AND (old.status IS DISTINCT FROM new.status))) EXECUTE FUNCTION public.cancel_open_payment_orders_for_closed_invoice();

CREATE TRIGGER clear_supplier_invoice_bank_entered BEFORE UPDATE OF paid_amount, status ON public.supplier_invoices FOR EACH ROW EXECUTE FUNCTION public.clear_supplier_invoice_bank_entered();

CREATE TRIGGER guard_kontantmetod_carry_link BEFORE UPDATE OF registration_journal_entry_id ON public.supplier_invoices FOR EACH ROW WHEN (((old.registration_journal_entry_id IS NOT NULL) AND (new.registration_journal_entry_id IS DISTINCT FROM old.registration_journal_entry_id))) EXECUTE FUNCTION public.guard_kontantmetod_carry_link();

CREATE TRIGGER guard_self_billing_identity BEFORE DELETE OR UPDATE ON public.supplier_invoices FOR EACH ROW EXECUTE FUNCTION public.guard_self_billing_identity();

CREATE TRIGGER guard_supplier_invoice_attest_marker_insert BEFORE INSERT ON public.supplier_invoices FOR EACH ROW WHEN (((new.approved_at IS NOT NULL) OR (new.approved_by IS NOT NULL))) EXECUTE FUNCTION public.guard_supplier_invoice_attest_marker();

CREATE TRIGGER guard_supplier_invoice_attest_marker_update BEFORE UPDATE OF approved_at, approved_by ON public.supplier_invoices FOR EACH ROW WHEN (((new.approved_at IS DISTINCT FROM old.approved_at) OR (new.approved_by IS DISTINCT FROM old.approved_by))) EXECUTE FUNCTION public.guard_supplier_invoice_attest_marker();

CREATE TRIGGER inherit_supplier_auto_debit BEFORE INSERT ON public.supplier_invoices FOR EACH ROW EXECUTE FUNCTION public.inherit_supplier_auto_debit();

CREATE TRIGGER set_updated_at_supplier_invoices BEFORE UPDATE ON public.supplier_invoices FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER supplier_invoices_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.supplier_invoices FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();
