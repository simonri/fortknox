CREATE TRIGGER audit_booking_template_library AFTER INSERT OR DELETE OR UPDATE ON public.booking_template_library FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER btl_updated_at BEFORE UPDATE ON public.booking_template_library FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
