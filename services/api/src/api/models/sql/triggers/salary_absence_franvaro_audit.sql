CREATE TRIGGER franvaro_audit_no_delete BEFORE DELETE ON public.salary_absence_franvaro_audit FOR EACH ROW EXECUTE FUNCTION public.franvaro_audit_immutable();

CREATE TRIGGER franvaro_audit_no_update BEFORE UPDATE ON public.salary_absence_franvaro_audit FOR EACH ROW EXECUTE FUNCTION public.franvaro_audit_immutable();
