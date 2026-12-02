CREATE TRIGGER audit_signing_request_signers AFTER INSERT OR DELETE OR UPDATE ON public.signing_request_signers FOR EACH ROW EXECUTE FUNCTION public.signing_signer_audit();

CREATE TRIGGER signing_request_signers_guard BEFORE DELETE OR UPDATE ON public.signing_request_signers FOR EACH ROW EXECUTE FUNCTION public.signing_request_signers_guard();

CREATE TRIGGER signing_signer_consistency BEFORE INSERT ON public.signing_request_signers FOR EACH ROW EXECUTE FUNCTION public.signing_signer_consistency();

CREATE TRIGGER zz_set_updated_at_signing_request_signers BEFORE UPDATE ON public.signing_request_signers FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
