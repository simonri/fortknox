CREATE CONSTRAINT TRIGGER bank_split_balance_guard AFTER INSERT OR DELETE OR UPDATE OF transaction_id, allocated_amount, role ON public.transaction_voucher_links DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.check_bank_split_balance();

CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.transaction_voucher_links FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_transaction_voucher_links_moved AFTER UPDATE OF journal_entry_id ON public.transaction_voucher_links FOR EACH ROW WHEN ((old.journal_entry_id IS DISTINCT FROM new.journal_entry_id)) EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER audit_transaction_voucher_links_removed AFTER DELETE ON public.transaction_voucher_links FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER cash_transaction_anchor_guard BEFORE INSERT OR UPDATE ON public.transaction_voucher_links FOR EACH ROW EXECUTE FUNCTION public.guard_cash_transaction_anchor();

CREATE TRIGGER check_voucher_link_is_bank_movement BEFORE INSERT OR UPDATE OF journal_entry_id ON public.transaction_voucher_links FOR EACH ROW EXECUTE FUNCTION public.block_voucher_link_to_non_bank_movement();

CREATE TRIGGER guard_sie_held_bank_link BEFORE INSERT OR DELETE OR UPDATE ON public.transaction_voucher_links FOR EACH ROW EXECUTE FUNCTION public.guard_sie_held_attachment();

CREATE TRIGGER transaction_voucher_links_release_when_verifikat_deleted AFTER DELETE ON public.transaction_voucher_links FOR EACH ROW EXECUTE FUNCTION public.release_bank_row_when_verifikat_deleted();

CREATE TRIGGER transaction_voucher_links_updated_at BEFORE UPDATE ON public.transaction_voucher_links FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
