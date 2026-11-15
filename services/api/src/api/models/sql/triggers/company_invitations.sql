CREATE TRIGGER company_invitations_updated_at BEFORE UPDATE ON public.company_invitations FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER enforce_company_invitation_role BEFORE INSERT OR UPDATE OF role ON public.company_invitations FOR EACH ROW EXECUTE FUNCTION public.enforce_company_invitation_role();
