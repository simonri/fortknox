CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.woocommerce_connections FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER ab_browser_confirmation_server_only BEFORE INSERT OR UPDATE ON public.woocommerce_connections FOR EACH ROW EXECUTE FUNCTION public.woocommerce_browser_confirmation_server_only();

CREATE TRIGGER set_updated_at_woocommerce_connections BEFORE UPDATE ON public.woocommerce_connections FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
