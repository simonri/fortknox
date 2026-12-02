CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.company_inboxes FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER company_inboxes_previous_follow_active AFTER UPDATE OF company_id ON public.company_inboxes FOR EACH ROW WHEN (((new.status = 'active'::text) AND (old.company_id IS DISTINCT FROM new.company_id))) EXECUTE FUNCTION public.company_inboxes_previous_follow_active();

CREATE TRIGGER company_inboxes_updated_at BEFORE UPDATE ON public.company_inboxes FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
