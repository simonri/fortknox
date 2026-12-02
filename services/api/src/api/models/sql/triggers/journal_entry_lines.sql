CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.journal_entry_lines FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role_via_parent('journal_entries', 'journal_entry_id');

CREATE TRIGGER audit_journal_entry_lines AFTER INSERT OR DELETE OR UPDATE ON public.journal_entry_lines FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER cash_history_journal_line_lock BEFORE INSERT OR DELETE OR UPDATE ON public.journal_entry_lines FOR EACH ROW EXECUTE FUNCTION public.lock_cash_history_for_journal_line();

CREATE TRIGGER enforce_journal_entry_line_immutability BEFORE INSERT OR DELETE OR UPDATE ON public.journal_entry_lines FOR EACH ROW EXECUTE FUNCTION public.enforce_journal_entry_line_immutability();

CREATE TRIGGER guard_counterparty_setoff_voucher_lines BEFORE INSERT OR UPDATE ON public.journal_entry_lines FOR EACH ROW WHEN ((current_setting('gnubok.allow_line_rattelse'::text, true) = 'true'::text)) EXECUTE FUNCTION public.guard_counterparty_setoff_voucher_lines();

CREATE TRIGGER guard_customer_loss_voucher_lines BEFORE INSERT OR UPDATE ON public.journal_entry_lines FOR EACH ROW WHEN ((current_setting('gnubok.allow_line_rattelse'::text, true) = 'true'::text)) EXECUTE FUNCTION public.guard_customer_loss_voucher_lines();

CREATE TRIGGER guard_posted_entry_line_delete BEFORE DELETE ON public.journal_entry_lines FOR EACH ROW EXECUTE FUNCTION public.guard_posted_entry_line_delete();

CREATE TRIGGER guard_sie_held_lines BEFORE INSERT OR DELETE OR UPDATE ON public.journal_entry_lines FOR EACH ROW EXECUTE FUNCTION public.guard_sie_held_lines();

CREATE TRIGGER journal_entry_lines_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.journal_entry_lines FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_journal_line_mutation();

CREATE TRIGGER ledger_days_lines_delete AFTER DELETE ON public.journal_entry_lines REFERENCING OLD TABLE AS old_lines FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_days_on_lines();

CREATE TRIGGER ledger_days_lines_insert AFTER INSERT ON public.journal_entry_lines REFERENCING NEW TABLE AS new_lines FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_days_on_lines();

CREATE TRIGGER ledger_days_lines_update AFTER UPDATE ON public.journal_entry_lines REFERENCING OLD TABLE AS old_lines NEW TABLE AS new_lines FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_days_on_lines();
