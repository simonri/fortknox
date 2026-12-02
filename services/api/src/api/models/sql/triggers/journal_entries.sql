CREATE CONSTRAINT TRIGGER check_balance_on_post AFTER UPDATE ON public.journal_entries DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (((new.status = 'posted'::text) AND (old.status = 'draft'::text))) EXECUTE FUNCTION public.check_journal_entry_balance();

CREATE CONSTRAINT TRIGGER check_balance_on_posted_insert AFTER INSERT ON public.journal_entries DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN ((new.status = 'posted'::text)) EXECUTE FUNCTION public.check_journal_entry_balance();

CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.journal_entries FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER aa_enforce_journal_entry_insert_shape BEFORE INSERT ON public.journal_entries FOR EACH ROW EXECUTE FUNCTION public.enforce_journal_entry_insert_shape();

CREATE TRIGGER audit_journal_entries AFTER INSERT OR DELETE OR UPDATE ON public.journal_entries FOR EACH ROW EXECUTE FUNCTION public.write_sie_header_audit();

CREATE TRIGGER enforce_journal_entry_immutability BEFORE DELETE OR UPDATE ON public.journal_entries FOR EACH ROW EXECUTE FUNCTION public.enforce_journal_entry_immutability();

CREATE TRIGGER enforce_period_lock BEFORE INSERT OR UPDATE ON public.journal_entries FOR EACH ROW EXECUTE FUNCTION public.enforce_period_lock();

CREATE TRIGGER enforce_retention_journal_entries BEFORE DELETE ON public.journal_entries FOR EACH ROW EXECUTE FUNCTION public.enforce_retention_journal_entries();

CREATE TRIGGER guard_bank_booking_context BEFORE INSERT OR UPDATE ON public.journal_entries FOR EACH ROW EXECUTE FUNCTION public.guard_bank_booking_context();

CREATE TRIGGER guard_bank_row_single_booking BEFORE INSERT OR UPDATE OF status ON public.journal_entries FOR EACH ROW EXECUTE FUNCTION public.guard_bank_row_single_booking();

CREATE TRIGGER guard_counterparty_setoff_voucher_date BEFORE UPDATE OF entry_date ON public.journal_entries FOR EACH ROW WHEN (((old.source_type = 'counterparty_setoff'::text) AND (old.status = 'posted'::text) AND (new.entry_date IS DISTINCT FROM old.entry_date))) EXECUTE FUNCTION public.guard_counterparty_setoff_voucher_date();

CREATE TRIGGER guard_customer_loss_voucher_date BEFORE UPDATE OF entry_date ON public.journal_entries FOR EACH ROW WHEN (((old.source_type = 'customer_loss'::text) AND (old.status = 'posted'::text) AND (new.entry_date IS DISTINCT FROM old.entry_date))) EXECUTE FUNCTION public.guard_customer_loss_voucher_date();

CREATE TRIGGER guard_kontantmetod_carried_cash_entry BEFORE INSERT OR UPDATE OF status ON public.journal_entries FOR EACH ROW WHEN (((new.status = 'posted'::text) AND (new.source_type = ANY (ARRAY['invoice_cash_payment'::text, 'supplier_invoice_cash_payment'::text])))) EXECUTE FUNCTION public.guard_kontantmetod_carried_cash_entry();

CREATE TRIGGER guard_kontantmetod_carry_delete BEFORE DELETE ON public.journal_entries FOR EACH ROW WHEN (((old.status = 'posted'::text) AND (old.source_type = 'year_end'::text))) EXECUTE FUNCTION public.guard_kontantmetod_carry_delete();

CREATE TRIGGER guard_posted_cancel BEFORE UPDATE ON public.journal_entries FOR EACH ROW WHEN (((old.status = 'posted'::text) AND (new.status = 'cancelled'::text))) EXECUTE FUNCTION public.guard_journal_entry_posted_cancel();

CREATE TRIGGER guard_sie_entry_provenance BEFORE INSERT OR UPDATE ON public.journal_entries FOR EACH ROW EXECUTE FUNCTION public.guard_sie_entry_provenance();

CREATE TRIGGER guard_sie_held_entry BEFORE INSERT OR UPDATE ON public.journal_entries FOR EACH ROW EXECUTE FUNCTION public.guard_sie_held_entry();

CREATE TRIGGER journal_entries_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.journal_entries FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER journal_entries_clear_je_suggestions_on_reversal AFTER UPDATE OF status ON public.journal_entries FOR EACH ROW WHEN (((new.status = 'reversed'::text) AND (old.status IS DISTINCT FROM 'reversed'::text))) EXECUTE FUNCTION public.clear_je_suggestions_on_reversal();

CREATE TRIGGER journal_entries_updated_at BEFORE UPDATE ON public.journal_entries FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER kontantmetod_carry_on_restore AFTER UPDATE OF status ON public.journal_entries FOR EACH ROW WHEN (((old.status = 'reversed'::text) AND (new.status = 'posted'::text))) EXECUTE FUNCTION public.kontantmetod_carry_on_restore();

CREATE TRIGGER kontantmetod_carry_on_reversal AFTER UPDATE OF status ON public.journal_entries FOR EACH ROW WHEN (((old.status = 'posted'::text) AND (new.status = ANY (ARRAY['reversed'::text, 'cancelled'::text])))) EXECUTE FUNCTION public.kontantmetod_carry_on_reversal();

CREATE TRIGGER ledger_days_entries_update AFTER UPDATE ON public.journal_entries REFERENCING OLD TABLE AS old_entries NEW TABLE AS new_entries FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_days_on_entries();

CREATE TRIGGER release_rot_rut_settlement_on_reversal AFTER UPDATE OF status ON public.journal_entries FOR EACH ROW WHEN (((new.status = 'reversed'::text) AND (old.status IS DISTINCT FROM 'reversed'::text))) EXECUTE FUNCTION public.release_rot_rut_settlement_on_reversal();

CREATE TRIGGER retain_sie_batch_entry BEFORE DELETE ON public.journal_entries FOR EACH ROW EXECUTE FUNCTION public.retain_sie_batch_entry();

CREATE TRIGGER retain_sie_undo_reversal BEFORE UPDATE OF status ON public.journal_entries FOR EACH ROW WHEN (((old.status = 'reversed'::text) AND (new.status = 'posted'::text) AND (old.import_batch_id IS NOT NULL))) EXECUTE FUNCTION public.retain_sie_undo_reversal();

CREATE TRIGGER set_committed_at BEFORE UPDATE ON public.journal_entries FOR EACH ROW EXECUTE FUNCTION public.set_committed_at();

CREATE TRIGGER stamp_journal_entry_committed_by BEFORE INSERT OR UPDATE ON public.journal_entries FOR EACH ROW EXECUTE FUNCTION public.stamp_journal_entry_committed_by();

CREATE TRIGGER stamp_journal_entry_verified_principal BEFORE INSERT OR UPDATE ON public.journal_entries FOR EACH ROW EXECUTE FUNCTION public.stamp_journal_entry_verified_principal();

CREATE TRIGGER trg_enforce_company_lock_date BEFORE INSERT OR UPDATE OF entry_date ON public.journal_entries FOR EACH ROW EXECUTE FUNCTION public.enforce_company_lock_date();

CREATE TRIGGER zz_enforce_entry_date_in_fiscal_period BEFORE INSERT OR UPDATE OF entry_date, fiscal_period_id, status ON public.journal_entries FOR EACH ROW EXECUTE FUNCTION public.enforce_entry_date_in_fiscal_period();

CREATE TRIGGER zz_ledger_days_entry_delete BEFORE DELETE ON public.journal_entries FOR EACH ROW EXECUTE FUNCTION public.ledger_days_on_entry_delete();
