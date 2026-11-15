CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.transaction_voucher_links FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER cash_transaction_anchor_guard BEFORE INSERT OR UPDATE ON public.transaction_voucher_links FOR EACH ROW EXECUTE FUNCTION public.guard_cash_transaction_anchor();

CREATE TRIGGER guard_sie_held_bank_link BEFORE INSERT OR DELETE OR UPDATE ON public.transaction_voucher_links FOR EACH ROW EXECUTE FUNCTION public.guard_sie_held_attachment();

CREATE TRIGGER transaction_voucher_links_release_when_verifikat_deleted AFTER DELETE ON public.transaction_voucher_links FOR EACH ROW EXECUTE FUNCTION public.release_bank_row_when_verifikat_deleted();

CREATE TRIGGER transaction_voucher_links_updated_at BEFORE UPDATE ON public.transaction_voucher_links FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
