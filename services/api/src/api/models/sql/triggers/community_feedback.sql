CREATE TRIGGER audit_community_feedback AFTER INSERT OR DELETE OR UPDATE ON public.community_feedback FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER guard_community_feedback BEFORE INSERT OR UPDATE ON public.community_feedback FOR EACH ROW EXECUTE FUNCTION public.guard_community_feedback();

CREATE TRIGGER set_updated_at_community_feedback BEFORE UPDATE ON public.community_feedback FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
