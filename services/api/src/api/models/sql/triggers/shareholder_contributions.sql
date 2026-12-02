CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.shareholder_contributions FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_shareholder_contributions AFTER INSERT OR DELETE OR UPDATE ON public.shareholder_contributions FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_shareholder_contributions BEFORE UPDATE ON public.shareholder_contributions FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER shareholder_contributions_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.shareholder_contributions FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER shareholder_contributions_guard BEFORE DELETE OR UPDATE ON public.shareholder_contributions FOR EACH ROW EXECUTE FUNCTION public.shareholder_contributions_guard();
