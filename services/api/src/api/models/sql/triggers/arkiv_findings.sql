CREATE TRIGGER arkiv_findings_guard BEFORE UPDATE ON public.arkiv_findings FOR EACH ROW EXECUTE FUNCTION public.arkiv_findings_guard();
