CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.journal_entry_no_doc_required FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER set_updated_at BEFORE UPDATE ON public.journal_entry_no_doc_required FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
