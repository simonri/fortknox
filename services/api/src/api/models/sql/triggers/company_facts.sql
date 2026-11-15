CREATE TRIGGER company_facts_guard BEFORE DELETE OR UPDATE ON public.company_facts FOR EACH ROW EXECUTE FUNCTION public.company_facts_guard();
