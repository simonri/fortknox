CREATE TRIGGER mcp_tasks_updated_at BEFORE UPDATE ON public.mcp_tasks FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
