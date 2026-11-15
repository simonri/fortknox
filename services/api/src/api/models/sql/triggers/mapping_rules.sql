CREATE TRIGGER audit_mapping_rules AFTER INSERT OR DELETE OR UPDATE ON public.mapping_rules FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER mapping_rules_updated_at BEFORE UPDATE ON public.mapping_rules FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();
