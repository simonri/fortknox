CREATE TRIGGER company_skills_audit AFTER INSERT OR DELETE OR UPDATE ON public.company_skills FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER company_skills_guard BEFORE INSERT OR UPDATE ON public.company_skills FOR EACH ROW EXECUTE FUNCTION public.guard_company_skill_change();

CREATE TRIGGER company_skills_kind_frozen BEFORE UPDATE ON public.company_skills FOR EACH ROW EXECUTE FUNCTION public.freeze_company_skill_kind();

CREATE TRIGGER company_skills_updated_at BEFORE UPDATE ON public.company_skills FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
