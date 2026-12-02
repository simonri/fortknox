CREATE TRIGGER arrivals_append_only BEFORE DELETE OR UPDATE ON public.arrivals FOR EACH ROW EXECUTE FUNCTION public.arrivals_append_only();
