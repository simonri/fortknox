CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.agreements FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER agreements_updated_at BEFORE UPDATE ON public.agreements FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER audit_manual_agreements AFTER INSERT OR UPDATE ON public.agreements FOR EACH ROW WHEN ((new.origin = 'manual'::text)) EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER audit_manual_agreements_delete AFTER DELETE ON public.agreements FOR EACH ROW WHEN ((old.origin = 'manual'::text)) EXECUTE FUNCTION public.write_audit_log();
