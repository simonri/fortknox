CREATE TRIGGER agent_atom_registry_keep_withdrawal BEFORE UPDATE ON public.agent_atom_registry FOR EACH ROW WHEN ((old.tier = 'community'::text)) EXECUTE FUNCTION public.keep_community_withdrawal();

CREATE TRIGGER agent_atom_registry_updated_at BEFORE UPDATE ON public.agent_atom_registry FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
