CREATE TRIGGER byra_task_rules_guard BEFORE INSERT OR UPDATE ON public.byra_task_rules FOR EACH ROW EXECUTE FUNCTION public.byra_task_rules_guard();
