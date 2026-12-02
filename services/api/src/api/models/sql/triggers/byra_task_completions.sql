CREATE TRIGGER byra_task_completions_guard BEFORE INSERT ON public.byra_task_completions FOR EACH ROW EXECUTE FUNCTION public.byra_task_completions_guard();
