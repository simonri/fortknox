CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.arsredovisning_signature_requests FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER arsredovisning_sigreq_updated_at BEFORE UPDATE ON public.arsredovisning_signature_requests FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER audit_arsredovisning_signature_requests AFTER INSERT OR DELETE OR UPDATE ON public.arsredovisning_signature_requests FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER complete_annual_report_version_signing AFTER UPDATE ON public.arsredovisning_signature_requests FOR EACH ROW EXECUTE FUNCTION public.complete_annual_report_version_signing();

CREATE TRIGGER enforce_annual_report_signature_version_state BEFORE INSERT OR UPDATE ON public.arsredovisning_signature_requests FOR EACH ROW EXECUTE FUNCTION public.enforce_annual_report_signature_version_state();

CREATE TRIGGER enforce_signed_signature_request_immutability BEFORE UPDATE ON public.arsredovisning_signature_requests FOR EACH ROW EXECUTE FUNCTION public.enforce_signed_signature_request_immutability();

CREATE TRIGGER invalidate_annual_report_signer_roster_confirmation AFTER INSERT OR DELETE OR UPDATE ON public.arsredovisning_signature_requests FOR EACH ROW EXECUTE FUNCTION public.invalidate_annual_report_signer_roster_confirmation();

CREATE TRIGGER serialize_annual_report_signature_signing BEFORE UPDATE ON public.arsredovisning_signature_requests FOR EACH ROW EXECUTE FUNCTION public.serialize_annual_report_signature_signing();

CREATE TRIGGER validate_arsredovisning_signature_version_links BEFORE INSERT OR UPDATE ON public.arsredovisning_signature_requests FOR EACH ROW EXECUTE FUNCTION public.validate_annual_report_company_links();
