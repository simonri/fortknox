CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.capital_changes FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_capital_changes AFTER INSERT OR DELETE OR UPDATE ON public.capital_changes FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER capital_changes_block_migration_reset_source_mutation BEFORE INSERT OR DELETE OR UPDATE ON public.capital_changes FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_mutation();

CREATE TRIGGER capital_changes_guard BEFORE DELETE OR UPDATE ON public.capital_changes FOR EACH ROW EXECUTE FUNCTION public.capital_changes_guard();

CREATE TRIGGER set_updated_at_capital_changes BEFORE UPDATE ON public.capital_changes FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
