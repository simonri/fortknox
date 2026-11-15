CREATE TRIGGER enforce_team_kind_ops_only BEFORE UPDATE ON public.teams FOR EACH ROW EXECUTE FUNCTION public.enforce_team_kind_ops_only();

CREATE TRIGGER teams_updated_at BEFORE UPDATE ON public.teams FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER trg_seed_byra_team_multi_user AFTER INSERT OR UPDATE OF kind ON public.teams FOR EACH ROW EXECUTE FUNCTION public.seed_byra_team_multi_user();
