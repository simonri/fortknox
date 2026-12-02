CREATE TRIGGER set_updated_at_company_grant_uses BEFORE UPDATE ON public.company_grant_uses FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
