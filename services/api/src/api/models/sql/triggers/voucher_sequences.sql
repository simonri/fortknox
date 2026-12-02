CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.voucher_sequences FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER voucher_sequences_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.voucher_sequences FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER voucher_sequences_updated_at BEFORE UPDATE ON public.voucher_sequences FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER voucher_sequences_written_by_numbering_functions BEFORE INSERT OR DELETE OR UPDATE ON public.voucher_sequences FOR EACH ROW EXECUTE FUNCTION public.guard_voucher_sequence_writer();
