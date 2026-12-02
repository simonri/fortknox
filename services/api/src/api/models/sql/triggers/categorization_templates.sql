CREATE TRIGGER audit_categorization_templates AFTER INSERT OR DELETE ON public.categorization_templates FOR EACH ROW EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER audit_categorization_templates_update AFTER UPDATE ON public.categorization_templates FOR EACH ROW WHEN (((to_jsonb(old.*) - ARRAY['occurrence_count'::text, 'confidence'::text, 'last_seen_date'::text, 'updated_at'::text, 'counterparty_aliases'::text]) IS DISTINCT FROM (to_jsonb(new.*) - ARRAY['occurrence_count'::text, 'confidence'::text, 'last_seen_date'::text, 'updated_at'::text, 'counterparty_aliases'::text]))) EXECUTE FUNCTION public.write_audit_log();

CREATE TRIGGER categorization_templates_updated_at BEFORE UPDATE ON public.categorization_templates FOR EACH ROW EXECUTE FUNCTION public.update_updated_at_column();

CREATE TRIGGER trg_categorization_templates_sync_mode BEFORE INSERT OR UPDATE ON public.categorization_templates FOR EACH ROW EXECUTE FUNCTION public.categorization_templates_sync_mode();

CREATE TRIGGER trg_categorization_templates_version BEFORE UPDATE ON public.categorization_templates FOR EACH ROW EXECUTE FUNCTION public.categorization_templates_bump_version();
