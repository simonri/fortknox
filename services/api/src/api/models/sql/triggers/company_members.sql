CREATE TRIGGER company_members_block_migration_reset_source_insert BEFORE INSERT ON public.company_members FOR EACH ROW EXECUTE FUNCTION public.block_migration_reset_source_member_insert();

CREATE TRIGGER company_members_updated_at BEFORE UPDATE ON public.company_members FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER enforce_company_member_role_on_insert BEFORE INSERT ON public.company_members FOR EACH ROW EXECUTE FUNCTION public.enforce_company_member_role_on_insert();

CREATE TRIGGER enforce_company_member_role_transitions BEFORE UPDATE ON public.company_members FOR EACH ROW EXECUTE FUNCTION public.enforce_company_member_role_transitions();
