CREATE TRIGGER signing_private_consistency BEFORE INSERT ON public.signing_signer_private FOR EACH ROW EXECUTE FUNCTION public.signing_private_consistency();

CREATE TRIGGER signing_signer_private_guard BEFORE DELETE OR UPDATE ON public.signing_signer_private FOR EACH ROW EXECUTE FUNCTION public.signing_signer_private_guard();

CREATE TRIGGER zz_set_updated_at_signing_signer_private BEFORE UPDATE ON public.signing_signer_private FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
