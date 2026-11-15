CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.webshop_store_settings FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_webshop_store_settings AFTER INSERT OR DELETE OR UPDATE ON public.webshop_store_settings FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_webshop_store_settings BEFORE UPDATE ON public.webshop_store_settings FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
