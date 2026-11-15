CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.stripe_connections FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER set_updated_at_stripe_connections BEFORE UPDATE ON public.stripe_connections FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
