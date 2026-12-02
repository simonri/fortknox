CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.transactions FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_transactions_anchor AFTER UPDATE OF journal_entry_id ON public.transactions FOR EACH ROW WHEN (((old.journal_entry_id IS NOT NULL) AND (old.journal_entry_id IS DISTINCT FROM new.journal_entry_id))) EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER cash_transaction_binding_guard BEFORE INSERT OR UPDATE ON public.transactions FOR EACH ROW EXECUTE FUNCTION public.guard_cash_transaction_binding();

CREATE TRIGGER check_transaction_link_not_opening_balance BEFORE INSERT OR UPDATE OF journal_entry_id ON public.transactions FOR EACH ROW EXECUTE FUNCTION public.block_transaction_link_to_opening_balance();

CREATE TRIGGER enforce_transactions_document_immutability BEFORE UPDATE OF document_id ON public.transactions FOR EACH ROW EXECUTE FUNCTION public.enforce_transactions_document_immutability();

CREATE TRIGGER guard_sie_held_bank_pointer BEFORE INSERT OR DELETE OR UPDATE ON public.transactions FOR EACH ROW EXECUTE FUNCTION public.guard_sie_held_attachment();

CREATE TRIGGER transactions_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.transactions FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER transactions_clear_potential_je BEFORE INSERT OR UPDATE ON public.transactions FOR EACH ROW EXECUTE FUNCTION public.clear_potential_journal_entry_on_close();

CREATE TRIGGER transactions_clear_sibling_je_suggestions AFTER UPDATE OF journal_entry_id ON public.transactions FOR EACH ROW WHEN (((new.journal_entry_id IS NOT NULL) AND (new.journal_entry_id IS DISTINCT FROM old.journal_entry_id))) EXECUTE FUNCTION public.clear_sibling_je_suggestions_on_link();

CREATE TRIGGER transactions_link_basis_1_note_stamp BEFORE UPDATE OF link_basis, link_evidence ON public.transactions FOR EACH ROW EXECUTE FUNCTION public.transactions_link_basis_note_stamp();

CREATE TRIGGER transactions_link_basis_2_follows_link BEFORE UPDATE OF journal_entry_id ON public.transactions FOR EACH ROW EXECUTE FUNCTION public.transactions_link_basis_follows_link();

CREATE TRIGGER transactions_own_booking_clears_method BEFORE UPDATE OF journal_entry_id ON public.transactions FOR EACH ROW WHEN (((new.journal_entry_id IS NOT NULL) AND (new.journal_entry_id IS DISTINCT FROM old.journal_entry_id) AND (new.reconciliation_method IS NOT NULL))) EXECUTE FUNCTION public.transactions_own_booking_clears_method();

CREATE TRIGGER transactions_release_when_verifikat_deleted AFTER UPDATE OF journal_entry_id ON public.transactions FOR EACH ROW WHEN (((old.journal_entry_id IS NOT NULL) AND (new.journal_entry_id IS NULL) AND (new.is_business IS TRUE))) EXECUTE FUNCTION public.release_bank_row_when_verifikat_deleted();

CREATE TRIGGER transactions_updated_at BEFORE UPDATE ON public.transactions FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER trg_block_contradictory_invoice_denorm BEFORE INSERT OR UPDATE OF invoice_id, supplier_invoice_id ON public.transactions FOR EACH ROW EXECUTE FUNCTION public.block_contradictory_invoice_denorm();
