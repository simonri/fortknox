CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.share_classes FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_share_classes AFTER INSERT OR DELETE OR UPDATE ON public.share_classes FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_share_classes BEFORE UPDATE ON public.share_classes FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER share_classes_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.share_classes FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER share_classes_note_change AFTER UPDATE ON public.share_classes FOR EACH ROW EXECUTE FUNCTION public.share_classes_note_change();
