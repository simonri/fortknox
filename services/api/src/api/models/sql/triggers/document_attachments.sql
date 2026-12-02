CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.document_attachments FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_document_attachments AFTER INSERT OR DELETE OR UPDATE ON public.document_attachments FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER block_document_deletion BEFORE DELETE ON public.document_attachments FOR EACH ROW EXECUTE FUNCTION public.block_document_deletion();

CREATE TRIGGER block_invoice_attachment_document_deletion BEFORE DELETE ON public.document_attachments FOR EACH ROW EXECUTE FUNCTION public.block_invoice_attachment_document_deletion();

CREATE TRIGGER block_sent_invoice_document_deletion BEFORE DELETE ON public.document_attachments FOR EACH ROW EXECUTE FUNCTION public.block_sent_invoice_document_deletion();

CREATE TRIGGER document_attachments_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.document_attachments FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER document_attachments_updated_at BEFORE UPDATE ON public.document_attachments FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER enforce_document_journal_entry_immutability BEFORE UPDATE OF journal_entry_id, journal_entry_line_id ON public.document_attachments FOR EACH ROW EXECUTE FUNCTION public.enforce_document_journal_entry_immutability();

CREATE TRIGGER enforce_document_metadata_immutability BEFORE UPDATE ON public.document_attachments FOR EACH ROW EXECUTE FUNCTION public.enforce_document_metadata_immutability();

CREATE TRIGGER enforce_period_lock_documents BEFORE INSERT OR UPDATE ON public.document_attachments FOR EACH ROW EXECUTE FUNCTION public.enforce_period_lock_documents();

CREATE TRIGGER guard_document_storage_path BEFORE INSERT OR UPDATE OF storage_path, company_id ON public.document_attachments FOR EACH ROW EXECUTE FUNCTION public.guard_document_storage_path();

CREATE TRIGGER guard_sie_held_document BEFORE INSERT OR UPDATE ON public.document_attachments FOR EACH ROW EXECUTE FUNCTION public.guard_sie_held_attachment();
