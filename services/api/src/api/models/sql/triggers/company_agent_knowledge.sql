CREATE TRIGGER audit_company_agent_knowledge AFTER INSERT OR DELETE OR UPDATE ON public.company_agent_knowledge FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER guard_company_agent_knowledge BEFORE INSERT OR UPDATE ON public.company_agent_knowledge FOR EACH ROW EXECUTE FUNCTION public.guard_company_agent_knowledge();

CREATE TRIGGER set_updated_at_company_agent_knowledge BEFORE UPDATE ON public.company_agent_knowledge FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
