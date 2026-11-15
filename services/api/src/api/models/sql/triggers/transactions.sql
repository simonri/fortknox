CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.transactions FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER cash_transaction_binding_guard BEFORE INSERT OR UPDATE ON public.transactions FOR EACH ROW EXECUTE FUNCTION public.guard_cash_transaction_binding();

CREATE TRIGGER check_transaction_link_not_opening_balance BEFORE INSERT OR UPDATE OF journal_entry_id ON public.transactions FOR EACH ROW EXECUTE FUNCTION public.block_transaction_link_to_opening_balance();

CREATE TRIGGER enforce_transactions_document_immutability BEFORE UPDATE OF document_id ON public.transactions FOR EACH ROW EXECUTE FUNCTION public.enforce_transactions_document_immutability();

CREATE TRIGGER guard_sie_held_bank_pointer BEFORE INSERT OR DELETE OR UPDATE ON public.transactions FOR EACH ROW EXECUTE FUNCTION public.guard_sie_held_attachment();

CREATE TRIGGER transactions_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.transactions FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER transactions_updated_at BEFORE UPDATE ON public.transactions FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER trg_block_contradictory_invoice_denorm BEFORE INSERT OR UPDATE OF invoice_id, supplier_invoice_id ON public.transactions FOR EACH ROW EXECUTE FUNCTION public.block_contradictory_invoice_denorm();
