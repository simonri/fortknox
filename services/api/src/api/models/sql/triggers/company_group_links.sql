CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.company_group_links FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_company_group_links AFTER INSERT OR DELETE OR UPDATE ON public.company_group_links FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_company_group_links BEFORE UPDATE ON public.company_group_links FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
