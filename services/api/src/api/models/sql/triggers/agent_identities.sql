CREATE TRIGGER agent_identities_guard BEFORE UPDATE ON public.agent_identities FOR EACH ROW EXECUTE FUNCTION public.agent_identities_guard();

CREATE TRIGGER set_updated_at_agent_identities BEFORE UPDATE ON public.agent_identities FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
