CREATE TRIGGER audit_parties AFTER INSERT OR DELETE OR UPDATE ON public.parties FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER parties_share_register_guard BEFORE UPDATE ON public.parties FOR EACH ROW WHEN (((old.display_name IS DISTINCT FROM new.display_name) OR (old.org_number IS DISTINCT FROM new.org_number))) EXECUTE FUNCTION public.parties_share_register_guard();

CREATE TRIGGER parties_share_register_note AFTER UPDATE ON public.parties FOR EACH ROW WHEN (((old.display_name IS DISTINCT FROM new.display_name) OR (old.org_number IS DISTINCT FROM new.org_number))) EXECUTE FUNCTION public.parties_share_register_note();

CREATE TRIGGER set_updated_at_parties BEFORE UPDATE ON public.parties FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
