CREATE TRIGGER dimension_retag_log_immutable BEFORE DELETE OR UPDATE ON public.dimension_retag_log FOR EACH ROW EXECUTE FUNCTION public.dimension_retag_log_immutable();
