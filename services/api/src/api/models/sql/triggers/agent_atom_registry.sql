CREATE TRIGGER agent_atom_registry_updated_at BEFORE UPDATE ON public.agent_atom_registry FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
