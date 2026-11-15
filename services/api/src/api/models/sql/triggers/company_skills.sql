CREATE TRIGGER company_skills_audit AFTER INSERT OR DELETE OR UPDATE ON public.company_skills FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER company_skills_guard BEFORE INSERT OR UPDATE ON public.company_skills FOR EACH ROW EXECUTE FUNCTION public.guard_company_skill_change();

CREATE TRIGGER company_skills_hide_withdrawn AFTER UPDATE OF share_status ON public.company_skills FOR EACH ROW WHEN (((old.share_status = ANY (ARRAY['submitted'::text, 'published'::text])) AND (new.share_status = 'private'::text))) EXECUTE FUNCTION public.hide_withdrawn_community_item();

CREATE TRIGGER company_skills_kind_frozen BEFORE UPDATE ON public.company_skills FOR EACH ROW EXECUTE FUNCTION public.freeze_company_skill_kind();

CREATE TRIGGER company_skills_updated_at BEFORE UPDATE ON public.company_skills FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
