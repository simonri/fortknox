CREATE TRIGGER enforce_team_member_role_transitions BEFORE INSERT OR UPDATE ON public.team_members FOR EACH ROW EXECUTE FUNCTION public.enforce_team_member_role_transitions();

CREATE TRIGGER team_member_managers_all_companies BEFORE UPDATE OF role ON public.team_members FOR EACH ROW EXECUTE FUNCTION public.team_member_managers_all_companies();

CREATE TRIGGER team_member_sync_all_companies AFTER UPDATE ON public.team_members FOR EACH ROW WHEN ((new.all_companies AND (NOT old.all_companies))) EXECUTE FUNCTION public.sync_team_member_to_companies();

CREATE TRIGGER team_member_sync_delete BEFORE DELETE ON public.team_members FOR EACH ROW EXECUTE FUNCTION public.remove_team_member_from_companies();

CREATE TRIGGER team_member_sync_insert AFTER INSERT ON public.team_members FOR EACH ROW EXECUTE FUNCTION public.sync_team_member_to_companies();

CREATE TRIGGER team_member_sync_role_update AFTER UPDATE OF role ON public.team_members FOR EACH ROW WHEN ((old.role IS DISTINCT FROM new.role)) EXECUTE FUNCTION public.resync_team_member_role_to_companies();

CREATE TRIGGER team_members_updated_at BEFORE UPDATE ON public.team_members FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
