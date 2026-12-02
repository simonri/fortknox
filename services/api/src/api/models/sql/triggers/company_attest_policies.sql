CREATE TRIGGER audit_company_attest_policies_insert AFTER INSERT ON public.company_attest_policies FOR EACH ROW EXECUTE FUNCTION public.audit_company_attest_policies();

CREATE TRIGGER audit_company_attest_policies_update AFTER UPDATE ON public.company_attest_policies FOR EACH ROW WHEN (((old.enabled IS DISTINCT FROM new.enabled) OR (old.threshold_amount IS DISTINCT FROM new.threshold_amount) OR (old.mode IS DISTINCT FROM new.mode) OR (old.attesters IS DISTINCT FROM new.attesters) OR (old.preparer_may_attest IS DISTINCT FROM new.preparer_may_attest) OR (old.two_step_from_sek IS DISTINCT FROM new.two_step_from_sek) OR (old.pre_attesters IS DISTINCT FROM new.pre_attesters) OR (old.project_attesters IS DISTINCT FROM new.project_attesters))) EXECUTE FUNCTION public.audit_company_attest_policies();

CREATE TRIGGER company_attest_policies_updated_at BEFORE UPDATE ON public.company_attest_policies FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
