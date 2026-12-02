CREATE TRIGGER arrival_outputs_append_only BEFORE DELETE OR UPDATE ON public.arrival_outputs FOR EACH ROW EXECUTE FUNCTION public.arrival_outputs_append_only();
