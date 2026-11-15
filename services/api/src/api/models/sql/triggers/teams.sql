CREATE TRIGGER enforce_team_kind_ops_only BEFORE UPDATE ON public.teams FOR EACH ROW EXECUTE FUNCTION public.enforce_team_kind_ops_only();

CREATE TRIGGER teams_updated_at BEFORE UPDATE ON public.teams FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
