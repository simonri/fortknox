CREATE TRIGGER aa_enforce_company_writer_role BEFORE INSERT OR DELETE OR UPDATE ON public.share_register_settings FOR EACH ROW EXECUTE FUNCTION public.enforce_company_writer_role();

CREATE TRIGGER audit_share_register_settings AFTER INSERT OR DELETE OR UPDATE ON public.share_register_settings FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER set_updated_at_share_register_settings BEFORE UPDATE ON public.share_register_settings FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER share_register_settings_setup BEFORE INSERT OR UPDATE ON public.share_register_settings FOR EACH ROW EXECUTE FUNCTION public.share_register_settings_setup();

CREATE TRIGGER share_register_settings_setup_note AFTER INSERT OR UPDATE ON public.share_register_settings FOR EACH ROW EXECUTE FUNCTION public.share_register_settings_setup_note();
